"""実行レビューの返却を原本の逐語引用と突き合わせて採用可否を確かめる。 pyfltr: allow-comment"""

import argparse
import hashlib
import pathlib
import re
import sys
from collections import Counter, defaultdict

from agent_toolkit._agents_server.result_projection import visible_result_lines
from agent_toolkit._atk import review_table
from agent_toolkit._plan import review_contract
from agent_toolkit._review import review_table_format

_OID = r"[0-9a-f]{40}"
_LOCAL_FIX = re.compile(rf"受理した完成条件: (\S+) 完成条件([^\s:]+)( 記録補完)? @ ({_OID}) — (.+)")
_LOCAL_RAW_FIX = re.compile(rf"受理した原文要求: (\S+) 原文要求([1-9][0-9]*)( 記録補完)? @ ({_OID}) — (.+)")
_LOCAL_CLAUSE_FIX = re.compile(rf"受理した条項: (\S+) 条項([1-9][0-9]*) 契約 ([0-9a-f]{{64}})( 記録補完)? @ ({_OID}) — (.+)")


def _originals(
    original_paths: list[pathlib.Path], manifest: pathlib.Path | None = None
) -> tuple[dict[str, pathlib.Path], dict[str, str]]:
    paths = {path.name: path for path in original_paths}
    if len(paths) != len(original_paths):
        raise ValueError("同じWI名の原本を複数指定できない")
    if manifest is not None:
        if not manifest.is_absolute() or not paths:
            raise ValueError("--originals には絶対パスと、確認するWI原本のファイル名が必要")
        fixed = review_contract.read_wi_originals(manifest, paths.keys())
        if any(path.resolve() != fixed[name][0].resolve() for name, path in paths.items()):
            raise ValueError("指定したWI原本のパスが起動時の原本一覧と一致しない。原本一覧のパスを渡す")
        return {name: path for name, (path, _text) in fixed.items()}, {name: text for name, (_path, text) in fixed.items()}
    return paths, {
        name: review_contract.normalize_wi_original(path.read_text(encoding="utf-8"), name) for name, path in paths.items()
    }


def _scope_names(path: pathlib.Path) -> list[str]:
    names = path.read_text(encoding="utf-8").splitlines()
    if not names or any(not name.strip() for name in names):
        raise ValueError(f"{path}: 対象識別子を空行なしで1行に1件指定する")
    return names


def _scope_differences(expected: list[str], observed: list[str]) -> list[str]:
    before, after = Counter(expected), Counter(observed)
    return [
        f"{label} {len(values)}件: {', '.join(sorted(values)[:5])}" + (" ほか" if len(values) > 5 else "")
        for label, values in (
            ("元集合に重複", [name for name, count in before.items() if count > 1]),
            ("実物の対応に重複", [name for name, count in after.items() if count > 1]),
            ("不足", before.keys() - after.keys()),
            ("余分", after.keys() - before.keys()),
        )
        if values
    ]


def _scope_evidence(result: str, parent: pathlib.Path, names: set[str]) -> dict[str, pathlib.Path]:
    evidence = {}
    for line in result.splitlines():
        name, marker, location = line.partition(" 固定対象証拠: ")
        if not marker or name not in names:
            continue
        path = pathlib.Path(location)
        if name in evidence or not path.is_absolute() or path.resolve().parent != parent:
            raise ValueError(f"{name}: 正式な返却と同じディレクトリにある固定対象証拠の絶対パスを1件記す")
        evidence[name] = path
    return evidence


def _condition_ids(
    table: str, originals: dict[str, str], paths: dict[str, pathlib.Path], names: list[str]
) -> dict[str, set[str]]:
    required = review_contract.condition_requirements(originals)
    review_contract.validate(table, required, originals=originals, original_paths=paths)
    result: dict[str, set[str]] = {name: set() for name in names}
    for name, number, kind, _, _ in review_contract.condition_rows(table):
        if name in result and kind in {"主要完成状態", "補足条件"}:
            result[name].add(number)
    return result


def _check_verdicts(name: str, expected: set[str], result: str, corrected: set[str], *, pending_observation: bool) -> None:
    pattern = re.compile(rf"{re.escape(name)} 完成条件([^\s:]+): (達成|未達|根拠不足) — 根拠: (\S.*)")
    verdicts: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for line in result.splitlines():
        if match := pattern.fullmatch(line):
            verdicts[match[1]].append((match[2], match[3]))
    failures = []
    rejects = [
        number
        for number, received in verdicts.items()
        if len(received) == 1 and received[0][0] == "未達" and _qualifier(received[0][1]) == "reject"
    ]
    if rejects and name not in review_contract.rejected_wis(result):
        failures.append(
            "`reject`は全体を不採用にしたWIだけに使い、全ての完成条件行を`未達 — 根拠: reject …`にする"
            f"（reject: 完成条件{'・'.join(sorted(rejects))}）"
        )
    for line in result.splitlines():
        if match := re.match(rf"{re.escape(name)} (完成条件[^\s:]*[〜～・][^\s:]*):", line):
            failures.append(
                f"{match[1]}: 範囲・中黒でまとめた判定行は読まない。1条件1行で書き、前のラウンドの判定を保つ行は"
                "根拠を`前回受理: <返却ファイル>:<行> — <今回も適用できる理由>`にする"
            )
        elif match := re.match(rf"{re.escape(name)} 原文要求(R[^\s:「]*)[:「]", line):
            failures.append(f"原文要求{match[1]}: 条件表の行は`完成条件{match[1]}`の名前で書く")
    for number in sorted(expected | verdicts.keys()):
        received = verdicts.get(number, [])
        if number not in expected:
            failures.append(f"完成条件{number}: 条件表にない判定")
        elif len(received) != 1:
            failures.append(f"完成条件{number}: 判定が無いか重複している")
        elif number not in corrected and not _acceptable(*received[0], pending_observation=pending_observation):
            hint = review_contract.pending_separator_hint(*received[0]) if pending_observation else ""
            failures.append(f"完成条件{number}: {received[0][0]}{hint}")
    if failures:
        raise ValueError(f"{name}: " + " / ".join(failures))


def _acceptable(verdict: str, evidence: str, *, pending_observation: bool) -> bool:
    if verdict == "達成":
        return True
    # pyfltr: allow-comment — 受領側が認可と実物を判定し、この検査は受理できる判定区分だけを通す。
    qualifier = _qualifier(evidence)
    if verdict == "未達":
        return qualifier in {"失効", "reject"}
    return qualifier == "任意の判断材料" or (
        pending_observation and review_contract.pending_observation_verdict(verdict, evidence)
    )


def _qualifier(evidence: str) -> str:
    return re.split(r"[:：\s]", evidence, maxsplit=1)[0]


def _verification_matches(path: pathlib.Path, label: str, head: str) -> bool:
    if not path.is_absolute() or not path.is_file():
        return False
    lines = path.read_text(encoding="utf-8").splitlines()
    versions = [line for line in lines if line.startswith("検証HEAD:")]
    condition = re.compile(rf"{re.escape(label)}: \S.*")
    return versions == [f"検証HEAD: {head}"] and sum(bool(condition.fullmatch(line)) for line in lines) == 1


def _check_fix_kind(unsupported: set[str], label: str, marker: str | None, *, same_head: bool) -> None:
    if bool(marker) != same_head:
        raise ValueError(f"{label}: 同じHEADで検証記録だけを補ったときに限り、@の直前に「記録補完」を付ける")
    if same_head and label not in unsupported:
        raise ValueError(f"{label}: 同じHEADで補えるのは元の判定が根拠不足の行だけ")


def _local_fixes(
    result: str,
    table: pathlib.Path,
    round_number: int,
    head: str,
    expected: dict[str, set[str]],
    originals: dict[str, str],
    contract: str | None,
    *,
    same_head: bool,
) -> tuple[dict[str, set[str]], set[str], dict[str, set[str]]]:
    rechecks = [line for line in result.splitlines() if line.startswith("再レビュー:")]
    if len(rechecks) != 1 or not re.fullmatch(r"再レビュー: 不要（\S.*）", rechecks[0]):
        raise ValueError("再レビュー不要が独立コンテキストレビューの返却で確定していない")
    rows = review_table.read_rows(table)
    current_rows = [row for row in rows if row[1] == "exec-review" and int(row[0]) == round_number]
    if not current_rows or any(int(row[0]) > round_number for row in rows if row[1] == "exec-review"):
        raise ValueError("最新の実行レビューの指摘管理表とラウンドを指定する")
    summary = review_table.summary(table, round_number)
    if summary["unanswered_count"]:
        raise ValueError("指摘管理表に未応答がある")
    if "前回確認版HEAD: なし" not in result.splitlines() and summary.get("recheck_pending_count"):
        raise ValueError("指摘管理表に前のラウンドの再確認待ちがある")
    corrected: dict[str, set[str]] = {name: set() for name in expected}
    clauses: set[str] = set()
    raw: dict[str, set[str]] = {}
    visible = visible_result_lines(result)
    raw_originals = {name: original for name, original in originals.items() if not expected[name]}
    digest = hashlib.sha256(contract.encode("utf-8")).hexdigest() if contract is not None else None
    numbers = set(review_contract.clause_numbers(contract)) if contract is not None else set()
    unsupported = {
        match[1] for line in visible_result_lines(result) if (match := re.fullmatch(r"([^:]+): 根拠不足 — 根拠: \S.*", line))
    }
    for row in current_rows:
        for line in review_table_format.response_content(row[5]).splitlines():
            if digest is not None and line.startswith("受理した条項:"):
                match = _LOCAL_CLAUSE_FIX.fullmatch(line)
                if match is None:
                    raise ValueError("受理した条項はWI、条項番号、契約のハッシュ、修正後HEAD、検証記録の絶対パスで指定する")
                name, number, checked_digest, marker, revision, location = match.groups()
                label = f"{name} 条項{number} 契約 {digest}"
                if (
                    (name not in expected if expected else name != "記録なし")
                    or number not in numbers
                    or number in clauses
                    or checked_digest != digest
                    or revision != head
                ):
                    raise ValueError(f"{label}: 修正後証拠のWI・条項・契約・HEADが異なるか重複している")
                _check_fix_kind(unsupported, f"条項{number}", marker, same_head=same_head)
                if not _verification_matches(pathlib.Path(location), label, head):
                    raise ValueError(f"{label}: 指定の修正後HEADと条項の検証記録が無い")
                clauses.add(number)
                continue
            if line.startswith("受理した原文要求:"):
                name, number = _accept_raw_fix(line, visible, head, raw_originals, raw, same_head=same_head)
                raw.setdefault(name, set()).add(number)
                continue
            if not line.startswith("受理した完成条件:"):
                continue
            match = _LOCAL_FIX.fullmatch(line)
            if not match:
                raise ValueError("管理表の受理した完成条件はWI、条件番号、修正後HEAD、検証記録の絶対パスで指定する")
            name, number, marker, revision, location = match.groups()
            if name not in expected:
                continue
            if number not in expected[name] or number in corrected[name] or revision != head:
                raise ValueError(f"{name} 完成条件{number}: 修正後証拠の条件・HEADが異なるか重複している")
            label = f"{name} 完成条件{number}"
            _check_fix_kind(unsupported, label, marker, same_head=same_head)
            if not _verification_matches(pathlib.Path(location), label, head):
                raise ValueError(f"{name} 完成条件{number}: 指定の修正後HEADと条件の検証記録が無い")
            corrected[name].add(number)
    if (raw or (clauses and not originals)) and rechecks[0] not in visible:
        raise ValueError("再レビュー不要が独立コンテキストレビューの本文で確定していない")
    if not clauses and not any(corrected.values()) and not raw:
        raise ValueError("指摘管理表にこの採用対象の受理した完成条件が無い")
    return corrected, clauses, raw


def _accept_raw_fix(
    line: str,
    visible: list[str],
    head: str,
    originals: dict[str, str],
    corrected: dict[str, set[str]],
    *,
    same_head: bool,
) -> tuple[str, str]:
    match = _LOCAL_RAW_FIX.fullmatch(line)
    if not match:
        raise ValueError("受理した原文要求はWI、原文要求番号、修正後HEAD、検証記録の絶対パスで指定する")
    name, number, marker, revision, location = match.groups()
    label = f"{name} 原文要求{number}"
    unit = review_contract.raw_origin_requirement_ids(originals[name]).get(number) if name in originals else None
    if unit is None or number in corrected.get(name, ()) or revision != head:
        raise ValueError(f"{label}: 修正後証拠のWI・原文要求・HEADが異なるか重複している")
    row = re.compile(rf"{re.escape(label)}「(.+)」: (達成|未達|根拠不足) — 根拠: (\S.*)")
    matches = [candidate.groups() for text in visible if (candidate := row.fullmatch(text))]
    if len(matches) != 1:
        raise ValueError(f"{label}: 修正する判定が無いか重複している")
    quote, verdict, evidence = matches[0]
    if " ".join(quote.split()) != unit or verdict == "達成" or _qualifier(evidence) == "reject":
        raise ValueError(f"{label}: 修正する判定が雛形の未達・根拠不足の原文要求と一致しない")
    unsupported = {label} if verdict == "根拠不足" else set()
    _check_fix_kind(unsupported, label, marker, same_head=same_head)
    if not _verification_matches(pathlib.Path(location), label, head):
        raise ValueError(f"{label}: 指定の修正後HEADと原文要求の検証記録が無い")
    return name, number


def _validate_scopes(
    result: str,
    parent: pathlib.Path,
    scopes: list[list[str]],
) -> None:
    names = {name for name, _ in scopes}
    evidence = _scope_evidence(result, parent, names)
    if names != evidence.keys():
        raise ValueError("固定対象のWI集合と、返却に記した固定対象証拠のWI集合が一致しない")
    differences = []
    for name, expected in scopes:
        if failures := _scope_differences(_scope_names(pathlib.Path(expected)), _scope_names(evidence[name])):
            differences.append(f"{name}: {'、'.join(failures)}")
    if differences:
        raise ValueError("固定した対象集合と実物の対応が一致しない: " + " / ".join(differences))


def main() -> int:
    parser = argparse.ArgumentParser(description="実行レビューの原文要求の判定を検証する")
    parser.add_argument(
        "paths",
        type=pathlib.Path,
        metavar="PATH",
        nargs="*",
        help="正式な実行レビュー返却、次いで今回確認するAWIの保存本文。雛形を出す場合はAWI本文だけ。",
    )
    parser.add_argument(
        "--emit-template",
        action="store_true",
        help="未記入の完成条件・原文要求（原文形式の本文も含む）・引用照合を検査と同じ番号で出力する。",
    )
    parser.add_argument(
        "--scope",
        nargs=2,
        metavar=("WI", "EXPECTED"),
        action="append",
        default=[],
        help="固定対象のWI名と元の対象一覧。実物に対応する一覧は返却の固定対象証拠から読む。",
    )
    parser.add_argument(
        "--review-head",
        help="--review-contract で返却を検査するときは完全OIDが必須。 --emit-template では指定不可。",
    )
    parser.add_argument("--review-contract", metavar="契約", help="検収した条件表の絶対パスか、単一条項の本文。")
    parser.add_argument("--originals", type=pathlib.Path, metavar="PATH", help="起動時に明示した保存WI原本一覧の絶対パス。")
    parser.add_argument(
        "--adoption-head", help="再レビュー不要の修正後の完全OID。検証記録だけの補完ならレビュー時と同じ完全OID。"
    )
    parser.add_argument(
        "--local-fix",
        nargs=2,
        metavar=("TABLE", "ROUND"),
        help="完成条件・原文要求・条項の修正を受理した指摘管理表とラウンド。対象WIなしの条項はWI名を「記録なし」とする。",
    )
    parser.add_argument(
        "--pending-observation", action="store_true", help="採用せず観測へ渡す時に限り、延期・公開後の判定を許す。"
    )
    args = parser.parse_args()
    if args.emit_template:
        if args.scope or args.review_head or args.local_fix or args.adoption_head or args.pending_observation:
            parser.error("--emit-templateは--review-contractとAWI本文だけを使う")
        return _emit_template(args.paths, args.review_contract, args.originals)
    if not args.paths or (len(args.paths) < 2 and not args.review_contract):
        parser.error("実行レビュー返却と、WI原本または条項を持つ --review-contract を指定する")
    report, *original_paths = args.paths
    if args.review_contract and not args.review_head or args.scope and not args.review_contract:
        parser.error("--review-contractの検査には--review-head、--scopeの検査にはその両方を指定する")
    if args.review_head and not re.fullmatch(_OID, args.review_head):
        parser.error("--review-headには完全OIDを指定する")
    if args.pending_observation and not args.review_contract:
        parser.error("--pending-observationは条件別判定の検査と合わせて指定する")
    if args.local_fix or args.adoption_head:
        if not args.local_fix or not args.adoption_head or not args.review_contract:
            parser.error("--local-fixと--adoption-headは条件別判定の検収で一緒に指定する")
        if not re.fullmatch(_OID, args.adoption_head):
            parser.error("--adoption-headには完全OIDを指定する")
    try:
        paths, originals = _originals(original_paths, args.originals)
        result = report.read_text(encoding="utf-8")
        if not args.local_fix:
            review_contract.validate_origin_verdicts(result, originals, pending_observation=args.pending_observation)
        if args.review_head:
            versions = [line.partition(":")[2].strip() for line in result.splitlines() if line.startswith("レビューHEAD:")]
            if (
                len(versions) == 1
                and versions[0]
                and versions[0] != args.review_head
                and args.review_head.startswith(versions[0])
            ):
                raise ValueError(
                    f"返却したレビューHEADが短縮OID（{versions[0]}）のため、採用に使うレビューHEADと一致しない。"
                    f"返却を`レビューHEAD: {args.review_head}`の完全OIDで書き直させる"
                )
            if versions != [args.review_head]:
                raise ValueError("返却したレビューHEADが採用に使うレビューHEADと一致しない")
        if args.review_contract:
            scoped_names = [name for name, _ in args.scope]
            if any(name not in originals for name in scoped_names) or len(scoped_names) != len(set(scoped_names)):
                raise ValueError("固定対象は原本と対応するWI名を重複せず指定する")
            table = review_contract.contract_text(args.review_contract)
            conditions = _condition_ids(table, originals, paths, list(originals))
            clause_only = not originals and not args.pending_observation and not review_contract.condition_rows(table)
            corrected, clauses, raw_fixes = (
                _local_fixes(
                    result,
                    pathlib.Path(args.local_fix[0]),
                    int(args.local_fix[1]),
                    args.adoption_head,
                    conditions,
                    originals,
                    table if clause_only or (args.pending_observation and originals) else None,
                    same_head=args.adoption_head == args.review_head,
                )
                if args.local_fix
                else ({}, set(), {})
            )
            review_contract.validate_clause_verdicts(
                table, visible_result_lines(result), require_achieved=True, corrected=clauses
            )
            if args.local_fix:
                review_contract.validate_origin_verdicts(
                    "\n".join(visible_result_lines(result)) if raw_fixes else result,
                    originals,
                    pending_observation=args.pending_observation,
                    corrected_raw=raw_fixes,
                )
            for name, expected in conditions.items():
                _check_verdicts(
                    name, expected, result, corrected.get(name, set()), pending_observation=args.pending_observation
                )
        if args.scope:
            _validate_scopes(result, report.resolve().parent, args.scope)
    except (ValueError, OSError) as error:
        print(f"原文要求の判定を受理できない: {error}", file=sys.stderr)
        return 1
    print("逐語引用の照合行と原文要求行がそろっている")
    if args.review_contract:
        print("指定のレビューHEADの条件別判定がそろっている")
    if args.scope:
        print("固定した元の対象と実物に対応する対象識別子がそろっている")
    return 0


_WI_NAME = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9]{3}\.md")
_REFERENCE_PATH = re.compile(r"^参照[:：]\s*(.+?)(?:「完成条件」|「完成条件|#完成条件)")


def _template_paths(paths: dict[str, pathlib.Path], table: str) -> dict[str, pathlib.Path]:
    rows = review_contract.condition_rows(table)
    references = {
        reference.name: reference
        for _name, _number, kind, content, _source in rows
        if kind == "補足条件" and (match := _REFERENCE_PATH.match(content.replace("`", "").strip()))
        for reference in [pathlib.Path(match[1].strip())]
    }
    contract_names = {row[0] for row in rows}
    unknown = [path for name, path in paths.items() if name not in contract_names and not _WI_NAME.fullmatch(name)]
    if unknown:
        expected = [str(path) for name, path in references.items() if name not in paths] or ["参照なし"]
        raise ValueError(
            f"渡した原本（{'、'.join(map(str, unknown))}）のファイル名が条件表のWI名に無い"
            f"（契約の参照が指す原本: {'、'.join(expected)}）。コピーはWI名のファイル名で保存し直して渡す"
        )
    return {name: references.get(name, path) for name, path in paths.items()}


def _emit_template(original_paths: list[pathlib.Path], contract: str | None, manifest: pathlib.Path | None = None) -> int:
    try:
        if contract is None:
            raise ValueError("--emit-templateには--review-contractを指定する")
        paths, originals = _originals(original_paths, manifest)
        table = review_contract.contract_text(contract)
        conditions = _condition_ids(
            table, originals, paths if manifest is not None else _template_paths(paths, table), list(originals)
        )
        lines = [f"条項{number}: 未達 — 根拠: 未記入" for number in review_contract.clause_numbers(table)]
        for name in originals:
            lines.extend(
                f"{name} 完成条件{number}: 未達 — 根拠: 未記入"
                for row_name, number, kind, _, _ in review_contract.condition_rows(table)
                if row_name == name and kind in {"主要完成状態", "補足条件"} and number in conditions[name]
            )
            passages = review_contract.origin_units(originals[name])
            units = [unit for passage in passages for unit in passage]
            lines.extend(f"{name} 原文要求{number}「{unit}」: 未達 — 根拠: 未記入" for number, unit in enumerate(units, 1))
            if not conditions[name]:
                lines.extend(
                    f"{name} 原文要求{number}「{unit}」: 未達 — 根拠: 未記入"
                    for number, unit in review_contract.raw_origin_requirement_ids(originals[name]).items()
                )
            lines.extend(f"{name} 引用照合{index}: 未達 — 根拠: 未記入" for index in range(1, len(passages) + 1))
    except (ValueError, OSError) as error:
        print(f"判定行の雛形を出せない: {error}", file=sys.stderr)
        return 1
    print("\n".join(lines))
    print(
        "注記: 行の名前・番号・原文は変えず、判定と根拠だけを観測してから書き換える。"
        "除外した原文要求の行は消し、`<WI> 引用除外<N>.<K>: <区分> — 根拠: <出所と理由>`を足す"
        "（Nは引用照合の番号、Kはそのブロックでの原文要求の出現順）。"
        "全体を`reject`で不採用にしたWIは、全ての完成条件行を`未達 — 根拠: reject: <不採用根拠の絶対パスと節名>`にし、"
        "原文要求の行は消して`引用除外<N>: reject`と`引用照合<N>: 除外`を書く。"
        "引用照合の`達成`の根拠には対応する原文要求の番号（`原文要求1・2`か`原文要求1〜3`）を書く",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
