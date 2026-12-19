"""run-skill報告の同期確認と、原稿冒頭の比較・表示、先送りの候補の表示。"""

import contextlib
import contextvars
import dataclasses
import functools
import io
import pathlib
import re
import stat
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Generator

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk import output_file as _output_file
from agent_toolkit._atk.managed_temp.creation import create_output_temp
from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._atk.wi import background_sync
from agent_toolkit._atk.wi import frontmatter as _frontmatter
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import uwi_body as _uwi
from agent_toolkit._atk.wi import uwi_thread as _uwi_thread
from agent_toolkit._atk.wi.constants import WI_TYPE_UWI
from agent_toolkit._atk.wi.layout import iter_entry_paths
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import markdown_headings as _markdown_headings
from agent_toolkit._common import skill_modes
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.quotation_heading import QUOTATION_HEADING
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as _git_command
from agent_toolkit._git import refs as _git_refs


@dataclasses.dataclass(frozen=True)
class RunReportGap:
    """報告の同期を確認できなかった段階。  pyfltr: allow-comment

    `reason`は段階ごとの固定の区分で、失敗の識別に使える。
    `detail`は段階に固有の観測値（ファイル名、commitなど）で、失敗の調査に使う。
    `confirmed_unsynced`は未同期を観測できた場合だけ真となる。
    """

    reason: str
    detail: dict[str, object]
    confirmed_unsynced: bool = False


_CANDIDATE_LIMIT = 5
"""報告用UWIが見つからない時に示す、近い候補の上限件数。  pyfltr: allow-comment"""


def _report_communication_gap(error: OSError | subprocess.SubprocessError) -> RunReportGap:
    stderr = getattr(error, "stderr", None)
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    return RunReportGap("リモートとの通信結果を確認できない", {"diagnostic": redact_secrets(stderr or str(error))})


def has_synced_run_report(private_notes: pathlib.Path, *, run_id: str, scope: str) -> bool:
    """当該実行の起動単位`scope`の報告UWIが、保存本文と同じ内容でcommit・必要なpushへ到達したかを返す。

    `scope`と報告の`scope`は、どちらも`skill_modes.canonical_scope`でそろえて比べる。
    """
    return check_run_report_sync(private_notes, run_id=run_id, scope=scope) is None


def check_run_report_sync(
    private_notes: pathlib.Path,
    *,
    run_id: str | None,
    scope: str,
    sync_report: bool = False,
    local_only: bool = False,
    weekly_slot: str | None = None,
    synced_names: list[str] | None = None,
) -> RunReportGap | None:
    """同期済みなら`None`、未同期なら確認できなかった段階を返す。  pyfltr: allow-comment

    条件に合う報告用UWIが複数あれば、最も同期に近い段階を返す。
    """
    expected = skill_modes.canonical_scope(scope)
    if not private_notes.is_dir():
        return RunReportGap("private-notesが無い", {"private_notes": str(private_notes)})
    with _wi_sync.repo_lock(private_notes, timeout=30):
        remote = merge_ref = ""
        remote_revision: str | None = None
        if not local_only and _wi_sync.has_remote(private_notes):
            branch = _git_refs.resolve_branch(private_notes, git_fn=lambda path, args: _git_command.output(args, path))
            if branch is None:
                return RunReportGap("追跡ブランチを解決できない", {"private_notes": str(private_notes)})
            remote = _git_command.output(["config", f"branch.{branch.branch}.remote"], private_notes).strip()
            merge_ref = _git_command.output(["config", f"branch.{branch.branch}.merge"], private_notes).strip()
            try:
                remote_query = _git_command.run(
                    ["ls-remote", "--exit-code", remote, merge_ref],
                    private_notes,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if remote_query.returncode == 2:
                    return RunReportGap("リモートの追跡先が無い", {"remote": remote, "merge_ref": merge_ref})
                remote_query.check_returncode()
            except (OSError, subprocess.SubprocessError) as error:
                return _report_communication_gap(error)
            remote_tip = remote_query.stdout.split()
            if not remote_tip:
                return RunReportGap("リモートの追跡先が無い", {"remote": remote, "merge_ref": merge_ref})
            remote_revision = remote_tip[0]
            known = _git_command.run(
                ["cat-file", "-e", f"{remote_revision}^{{commit}}"],
                private_notes,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if known.returncode != 0:
                try:
                    _git_command.run(
                        ["fetch", "--no-tags", remote, merge_ref],
                        private_notes,
                        check=True,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                except (OSError, subprocess.SubprocessError) as error:
                    return _report_communication_gap(error)
        gap: RunReportGap | None = None
        candidates: list[dict[str, object]] = []
        matched = 0
        unsaved: list[str] = []
        read_errors: list[OSError] = []
        for path in iter_entry_paths(private_notes, on_error=read_errors.append):
            try:
                content = path.read_text(encoding="utf-8") if stat.S_ISREG(path.stat().st_mode) else None
            except OSError as error:
                read_errors.append(error)
                continue
            if content is not None:
                parsed = _frontmatter.parse_frontmatter(content)
                if parsed is None:
                    continue
                data, _body = parsed
                saved_scope = data.get("scope")
                same_scope = isinstance(saved_scope, str) and skill_modes.canonical_scope(saved_scope) == expected
                saved_run = data.get("run_skill_run_id")
                if not (
                    data.get("type") == WI_TYPE_UWI
                    and data.get("source") == "run-skill"
                    and same_scope
                    and (data.get("run_skill_report") == "true" or bool(data.get("weekly_slot")))
                    and isinstance(saved_run, str)
                    and (run_id is None or saved_run == run_id)
                    and (weekly_slot is None or data.get("weekly_slot") == weekly_slot)
                ):
                    if (
                        data.get("type") == WI_TYPE_UWI
                        and data.get("source") == "run-skill"
                        and (same_scope or data.get("run_skill_run_id") == run_id)
                    ):
                        candidates.append(
                            {
                                "file": path.name,
                                **{
                                    key: data.get(key)
                                    for key in ("state", "scope", "run_skill_report", "run_skill_run_id", "weekly_slot")
                                },
                            }
                        )
                    continue
                matched += 1
                relative = path.relative_to(private_notes).as_posix()
                committed = _git_command.run(
                    ["-C", str(private_notes), "show", f"HEAD:{relative}"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                report_content = _run_report_content(content)
                if committed.returncode != 0 or _run_report_content(committed.stdout) != report_content:
                    if sync_report and not path.is_symlink():
                        unsaved.append(relative)
                    if gap is None:
                        head_state = "内容が異なる"
                        if committed.returncode != 0:
                            entry = _git_command.run(
                                ["ls-tree", "HEAD", "--", f":(literal){relative}"],
                                private_notes,
                                capture_output=True,
                                text=True,
                            )
                            head_state = "未commit" if entry.returncode == 0 and not entry.stdout else "照会不能"
                        gap = RunReportGap(
                            "報告用UWIがHEADのcommitと一致しない",
                            {"file": relative, "head": head_state},
                            confirmed_unsynced=head_state != "照会不能",
                        )
                    continue
                if remote_revision is None:
                    if synced_names is not None:
                        synced_names.append(path.name)
                    return None

                commit = ""
                for revision in _git_command.output(["log", "--format=%H", "--", relative], private_notes).splitlines():
                    historical = _git_command.run(
                        ["show", f"{revision}:{relative}"], private_notes, check=True, capture_output=True, text=True
                    ).stdout
                    if _run_report_content(historical) != report_content:
                        break
                    commit = revision
                if not commit:
                    continue
                reached = _git_command.run(
                    ["-C", str(private_notes), "merge-base", "--is-ancestor", commit, remote_revision],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if reached.returncode == 0:
                    if synced_names is not None:
                        synced_names.append(path.name)
                    return None
                gap = RunReportGap(
                    "報告用UWIのcommitがリモートへ未到達",
                    {"file": relative, "commit": commit, "remote_revision": remote_revision},
                    confirmed_unsynced=reached.returncode == 1,
                )
        if read_errors:
            return RunReportGap("報告用UWIの保存先を確認できない", {"path": read_errors[0].filename})
        repaired = matched == 1 and len(unsaved) == 1
        if repaired:
            if remote_revision is not None and _git_command.output(["rev-parse", "HEAD"], private_notes) != remote_revision:
                return RunReportGap("報告の回復を保留", {"理由": "HEADがリモート先端と異なるため、通常の同期が必要"})
            stage = "commit"
            try:
                _wi_sync.commit_and_push(private_notes, "chore: 振り返りbatchの報告を同期", unsaved, skip_push=True)
                if remote_revision is not None:
                    stage = "push"
                    head = _git_command.output(["rev-parse", "HEAD"], private_notes)
                    parents = _git_command.output(["rev-list", "--parents", "-n", "1", head], private_notes).split()
                    if parents != [head, remote_revision]:
                        return RunReportGap("報告の回復を保留", {"理由": "報告1件のcommitだけを確認できない"})
                    _git_command.run(
                        [
                            "push",
                            "--no-follow-tags",
                            "--recurse-submodules=no",
                            f"--force-with-lease={merge_ref}:{remote_revision}",
                            remote,
                            f"{head}:{merge_ref}",
                        ],
                        private_notes,
                        check=True,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                stderr = getattr(error, "stderr", None)
                if isinstance(stderr, bytes):
                    stderr = stderr.decode("utf-8", errors="replace")
                message = redact_secrets(stderr or str(error))[-2000:]
                return RunReportGap("報告の回復に失敗", {"段階": stage, "診断": message})
    if repaired:
        if local_only:
            background_sync.finish_local_save(private_notes, 0, skip=False)
        return check_run_report_sync(
            private_notes, run_id=run_id, scope=scope, local_only=local_only, weekly_slot=weekly_slot, synced_names=synced_names
        )
    if gap is not None:
        return gap
    if matched == 0:
        root = _git_command.run(["rev-parse", "--show-toplevel"], private_notes, capture_output=True, text=True)
        if root.returncode != 0 or pathlib.Path(root.stdout.strip()).resolve() != private_notes.resolve():
            return RunReportGap("private-notesのGit作業ツリーを確認できない", {"private_notes": str(private_notes)})
    candidates.sort(key=lambda item: str(item["file"]), reverse=True)
    return RunReportGap(
        "報告用UWIが無い",
        {"run_id": run_id, "scope": expected, "candidates": candidates[:_CANDIDATE_LIMIT], "candidate_count": len(candidates)},
        confirmed_unsynced=matched == 0,
    )


def has_committed_run_report(private_notes: pathlib.Path, *, run_id: str, scope: str) -> bool:
    return check_run_report_sync(private_notes, run_id=run_id, scope=scope, local_only=True) is None


def _run_report_content(content: str) -> tuple[dict[str, object], str] | None:
    parsed = _frontmatter.parse_frontmatter(content)
    if parsed is None:
        return None
    data, body = parsed

    return {key: value for key, value in data.items() if key != "state"}, body.rsplit(_uwi.ANSWER_MARKER, 1)[0]


def draft_openings(messages: list[str], sources: list[str], *, is_uwi: bool = False) -> list[tuple[str, str]]:
    openings: list[tuple[str, str]] = []
    for message, source in zip(messages, sources, strict=True):
        raw = message.removeprefix("\ufeff")
        normalized = _frontmatter.normalize_newlines(raw)
        parsed = _frontmatter.parse_frontmatter(normalized)
        lines = re.findall(r"[^\r\n]*(?:\r\n|\r|\n|$)", raw)
        if parsed is not None:
            prefix = normalized[: len(normalized) - len(parsed[1])]
            lines = lines[prefix.count("\n") :]
        body = "".join(lines)
        if is_uwi and (thread := _uwi_thread.parse_or_none(body)) is not None:
            opening = _uwi_thread.readable(thread)
        elif is_uwi:
            opening = _uwi.question_opening(body)
        else:
            headings = [(token, name) for token, name in _markdown_headings.parse_headings(body, 1) if token.level == 0]
            start = headings[0][0].map[0] if headings and headings[0][0].map is not None else 0
            end = next(
                (
                    token.map[0]
                    for token, _name in _markdown_headings.parse_headings(body, 2)
                    if token.level == 0 and token.map is not None and token.map[0] > start
                ),
                len(lines),
            )
            opening = "".join(lines[start:end])
        openings.append((source, opening))
    return openings


def print_draft_openings(
    messages: list[str],
    sources: list[str],
    *,
    output_paths: list[str] | None = None,
    output_directory: Callable[[], pathlib.Path] | None = None,
    is_uwi: bool = False,
) -> None:
    saved: list[tuple[str, pathlib.Path, str]] = []
    directory = output_directory or _output_directory()
    try:
        openings = draft_openings(messages, sources, is_uwi=is_uwi)
        targets = [pathlib.Path(path).expanduser().resolve() for path in output_paths or ()]
        if output_paths is not None:
            if len(targets) != len(openings) or len(set(targets)) != len(targets):
                raise WebInputError(
                    Check.MISTAKE.explain("冒頭抜粋の保存先が原稿と一対一で対応しない"),
                    next_action="原稿と同じ件数・順序で異なる--opening-outputを指定する",
                )
            inputs = {pathlib.Path(path).expanduser().resolve() for path in sources}
            if inputs.intersection(targets):
                raise WebInputError(
                    Check.MISTAKE.explain("冒頭抜粋の出力先と原稿が同じ"),
                    next_action="作業用の--opening-outputを原稿と異なるパスに指定する",
                )
        for index, (source, opening) in enumerate(openings):
            if targets:
                path = targets[index]
                atomic_write(path, opening)
            else:
                filename = "draft-opening.md" if len(openings) == 1 else f"draft-opening-{index + 1}.md"
                path = _output_file.save_text(opening, directory, filename=filename)
            saved.append((source, path, opening))
    except (OSError, ManagedTempError) as error:
        raise WebInputError(
            f"原稿冒頭の一時保存に失敗した: {error}",
            next_action="managed-tempの権限・空き容量を確認し、同じ原稿でdry-runを再実行する",
        ) from error

    for source, path, opening in saved:
        print(f"原稿: {source}\n冒頭保存先: {path}\n冒頭文字数: {len(opening)}\n冒頭本文:")
        sys.stdout.write(opening)
        print("\n冒頭本文終了")


_dry_run_warnings: contextvars.ContextVar[list[tuple[int, str]] | None] = contextvars.ContextVar(
    "_dry_run_warnings", default=None
)


def report_dry_run_result(check: str, target: str = "") -> None:
    """dry-runの結果行を書く。同じdry-runで警告が出ていれば成功の行を出さず、警告の結果行にする。

    判定は`saving_dry_run_output`が集めた警告で行い、警告の発生元ごとの分岐を持たない。
    pyfltr: allow-comment
    """
    suffix = f": {target}" if target else ""
    warnings = _dry_run_warnings.get()
    if not warnings:
        _outcome.report_success(f"{check}が成立した（--dry-runのため保存していない）{suffix}")
        return
    _outcome.report_warning(
        f"dry-runで警告が{len(warnings)}件出たため、{check}は成立していない（--dry-runのため保存していない）{suffix}",
        next_action="上の警告の原因を除いてdry-runをやり直す",
    )


def _output_directory() -> Callable[[], pathlib.Path]:
    return functools.cache(lambda: create_output_temp("wi-draft"))


@contextlib.contextmanager
def saving_dry_run_output() -> Generator[Callable[[], pathlib.Path]]:
    """dry-runの標準出力と標準エラーの警告を発生順に保存し、標準出力の最後に保存先を示す。

    保存先のディレクトリを作る関数を渡し、冒頭の抽出を同じディレクトリへ置けるようにする。

    レビュー担当へ先送りの候補を含む出力をファイルで渡せるよう、呼び出し元にリダイレクトさせずに保存する。
    保存を終えてから標準出力へ書くため、保存に失敗した実行は表示を有効な結果として残さずに非0で終了する。
    検証の失敗など本体が正常に終わらなかったときは、保存せずに受け取った出力をそのまま標準出力へ書く。
    pyfltr: allow-comment
    """
    buffer = io.StringIO(newline="")
    warnings: list[tuple[int, str]] = []
    directory = _output_directory()

    def record_warning(text: str) -> None:
        warnings.append((buffer.tell(), text))

    token = _dry_run_warnings.set(warnings)
    try:
        with contextlib.redirect_stdout(buffer), _outcome.recording_stderr_warnings(record_warning):
            yield directory
    except BaseException:
        sys.stdout.write(buffer.getvalue())
        raise
    finally:
        _dry_run_warnings.reset(token)
    text = buffer.getvalue()
    document: list[str] = []
    start = 0
    for position, warning in warnings:
        document.extend((text[start:position], warning))
        start = position
    document.append(text[start:])
    try:
        path = _output_file.save_text("".join(document), directory, filename="dry-run-output.txt")
    except (OSError, ManagedTempError) as error:
        _outcome.report_failure(
            f"dry-runの出力の一時保存に失敗したため、検証結果を表示しない: {error}",
            next_action="managed-tempの権限・空き容量を確認し、同じ原稿でdry-runを再実行する",
        )
        sys.exit(1)
    sys.stdout.write(text)
    print(f"出力保存先: {path}")


DEFERRAL_PATTERN = re.compile(
    r"(?P<phase>計画(?:で|工程|段階)|実装(?:で|時)|着手(?:時|前)|処理(?:時|の時点|の最初))"
    r"(?=[^。]*?(?P<verb>決め|確定|選|確かめ|調べ|測))|"
    r"と(?:分かったら|判明したら)|であれば[^。]*のまま|未確認(?:であり|のため)"
)

_DEFERRAL_HEADING = re.compile(r"^ {0,3}#{2,6}[ \t]+.*(?P<word>確かめる対象|確認事項)")


def deferral_candidates(message: str) -> list[tuple[int, str]]:
    return [(number, line) for number, line, _ in _deferral_rows(message)]


def _matched_phrases(line: str) -> tuple[str, ...]:
    if re.match(r"^ {0,3}#{1,6}[ \t]+", line):
        return (heading.group("word"),) if (heading := _DEFERRAL_HEADING.match(line)) else ()
    if re.match(r"^\s*(?:-\s+)?登録時に照合しなかった変更:", line):
        return ()
    phrases = [f"{match['phase']}…{match['verb']}" if match["phase"] else match[0] for match in DEFERRAL_PATTERN.finditer(line)]
    return tuple(dict.fromkeys(phrases))


def _deferral_rows(message: str) -> list[tuple[int, str, tuple[str, ...]]]:
    normalized = _frontmatter.normalize_newlines(message.removeprefix("\ufeff"))
    parsed = _frontmatter.parse_frontmatter(normalized)
    offset = 0 if parsed is None else normalized[: len(normalized) - len(parsed[1])].count("\n")
    body = normalized if parsed is None else parsed[1]
    eligible = _markdown_headings.without_literal_blocks(body, exclude_html=False)
    lines = eligible.split("\n")
    markdown = _markdown_headings.without_literal_blocks(body)
    headings = _markdown_headings.top_level_atx_headings(markdown, 2)
    for index, (token, name) in enumerate(headings):
        if name.strip() == QUOTATION_HEADING and token.map is not None and lines[token.map[0]].strip():
            following = headings[index + 1][0].map if index + 1 < len(headings) else None
            start, end = token.map[0], following[0] if following is not None else len(lines)
            lines[start:end] = [""] * (end - start)
    # 判定は可視部分の行で行い、表示は原稿の行のままにする（可視部分は`&page=1`などの実体参照を変える）  # pyfltr: allow-comment
    source_lines = body.split("\n")
    return [
        (offset + index + 1, source_lines[index].strip(), phrases)
        for index, line in enumerate(lines)
        if not line.lstrip().startswith(">") and (phrases := _matched_phrases(line))
    ]


_REVIEW_NOTICE_TAIL = (
    "反映内容・完成条件・手順・再開条件の意味を変えたなら、作成者と前提を共有しない担当に、"
    "変えた範囲とその直接影響を検収させ、指摘を直す。記録だけの変更なら対応は要らない。"
    "保存の成否は変えない"
    "（根拠: `agent-toolkit:draft-wi/SKILL.md`「保存前の確認」手順5と「投入」手順1）"
)


def appended_requirement_heading(message: str) -> str | None:
    """追記原稿のうち、要件を足す追記の見出し（`## 追記:`で始まるH2）を返す。なければ`None`。  pyfltr: allow-comment"""
    for _token, heading in _markdown_headings.parse_headings(_frontmatter.normalize_newlines(message), 2):
        if heading.strip().startswith("追記:"):
            return heading.strip()
    return None


_BODY_LIMIT = 4000


def print_body_length(body: str, source: str | None) -> None:
    if len(body) <= _BODY_LIMIT:
        return
    headings = _markdown_headings.top_level_atx_headings(body, 2)
    line_sizes = [len(line) + 1 for line in body.split("\n")]
    line_sizes[-1] -= 1
    sections = [(0, "冒頭")]
    for token, name in headings:
        assert token.map is not None
        sections.append((token.map[0], name.strip()))
    lengths: list[tuple[str, int]] = []
    for index, (start, name) in enumerate(sections):
        end = sections[index + 1][0] if index + 1 < len(sections) else len(line_sizes)
        if name != QUOTATION_HEADING and start < end:
            lengths.append((name, sum(line_sizes[start:end])))
    total = sum(size for _, size in lengths)
    if total > _BODY_LIMIT:
        label = f"（{source}）" if source else ""
        detail = "、".join(f"{name}: {size:,}字" for name, size in lengths)
        _outcome.report_info(f"本文{label}は逐語引用を除き{total:,}字（上限{_BODY_LIMIT:,}字）。{detail}。保存の成否は変えない")


def print_requirement_review_notice(reason: str, filename: str) -> None:
    """エージェントがAWIの要件を変えうる保存をしたとき、別担当の検収が要ることを`情報:`行で示す。  pyfltr: allow-comment"""
    _outcome.report_info(f"要件を変えうる保存（{filename}、{reason}）。{_REVIEW_NOTICE_TAIL}")


def print_deferral_candidates(messages: list[str], sources: list[str], *, previous: str | None = None) -> None:
    """AWIの原稿ごとに先送りの候補を`情報:`の行で示す。候補がない原稿は何も出さない。"""
    for message, source in zip(messages, sources, strict=True):
        candidates = _deferral_rows(message)
        if previous is not None:
            remaining = Counter(line for _, line in deferral_candidates(previous))
            new_candidates = []
            for number, line, phrases in candidates:
                if remaining[line]:
                    remaining[line] -= 1
                else:
                    new_candidates.append((number, line, phrases))
            candidates = new_candidates
        if not candidates:
            continue
        _outcome.report_info(
            f"先送りの候補が{len(candidates)}行ある（{source}）。保存の成否は変えない。"
            "投入前レビューが行ごとに、処理へ残してよい事項かを判定する"
        )
        for number, line, phrases in candidates:
            _outcome.report_info(f"先送りの候補 {number}行目（一致: {'、'.join(phrases)}）: {line}")
