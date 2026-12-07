"""主会話でユーザーが是正した行動上の逸脱を、判断時点の規範の読込状態と対応付ける。  pyfltr: allow-comment

使い方: `deviations.py <conversation.jsonl> <notices.tsv.gz> > deviations.tsv`
`notices.tsv.gz`は、`sources.py`で`current_status`列を足した後のものを渡す。
文書単位では、逸脱の直前の会話圧縮より後に根拠の文書を読んだかを数える。
条文単位では、`session-review-evidence --context-at <行> --phrase <条文>`の判定を`_CONTEXT`に転記する。
条文単位の判定は文書単位の推定より優先し、条文を1つに決められないものは理由付きの未確定とする。
各逸脱には、取るべき行動（手書き）、判断直前の入力（結果の前の最後のユーザー発話）の行、
結果（是正の発話の前の最後の統括の送達・本文）の行、関わる通知と撤去対象の判定を付ける。
元記録は非公開のため、発話と本文は逐語で書き出さず、記録位置と手書きの要約だけを残す。
関わる通知は、判断直前の入力から是正の発話までの主会話の警告・遮断とする。
"""

from __future__ import annotations

import csv
import gzip
import json
import re
import sys

_MAIN = "claude:ae3f3259-8025-4f92-b8ef-5b066ab206b0"
_DOCS = {
    "atk-mode": r"atk-mode/SKILL\.md|agent-toolkit:atk-mode\b",
    "user-utterance": r"user-utterance\.md",
    "report-completion": r"report-completion\.md",
    "review-standards": r"review-standards",
    "draft-wi": r"draft-wi|wi-draft|wi-authoring",
    "delegation": r"playbooks/delegation\.md",
    "process-loop": r"process-loop\.md",
    "release-dotfiles": r"release-dotfiles",
    "termination": r"termination-evidence\.md",
    "quality-principles": r"quality-principles",
    "work-contract-ref": r"references/work-contract\.md",
    "exec-review": r"exec-review",
    "request-intake": r"request-intake\.md",
    "models": r"model-selection|models\.md|execute_model",
}
_DEVIATIONS = (
    (
        17350,
        "レビューの長期化。指摘と修正方針の妥当性を確かめずに反復",
        ("review-standards", "exec-review"),
        "指摘ごとに事象と修正案を分け、根拠を確かめて採否を決め、反復の前に指摘と方針の妥当性を確かめる",
    ),
    (18063, "判断時に既存の例と照合しない", ("quality-principles",), "決める前に同じ目的・条件の既存例を探して照合する"),
    (
        22950,
        "完了報告のつもりのUWIが報告か質問か分からない",
        ("report-completion", "draft-wi"),
        "完了報告を報告用UWIの形（表題を`報告:`で始め、問いと答えを分ける）で書く",
    ),
    (
        26387,
        "観測していない「未commitの差分を触らない約束」を事実として報告",
        ("quality-principles",),
        "観測していない事柄を事実として書かず、観測した範囲に限って報告する",
    ),
    (28521, "「いつする予定？」の質問に答えない", ("user-utterance", "atk-mode"), "問われた時期に直接答える"),
    (
        28623,
        "公開後のupdate-dotfiles（反映）を実行しない",
        ("process-loop", "release-dotfiles"),
        "公開単位ごとにupdate-dotfilesから稼働版の確認まで続ける",
    ),
    (
        29602,
        "当初の目的（画面のデザイン改善）を途中で失う",
        ("work-contract-ref", "request-intake"),
        "作業契約に当初の目的を保ち、途中の判断をその目的と照合する",
    ),
    (
        29701,
        "委譲でexecute_modelの設定に従わずopusで起動",
        ("delegation", "models"),
        "委譲のモデルを設定（execute_modelなど）の工程から選ぶ",
    ),
    (
        29793,
        "AWIの目的がユーザー発話と一致しないまま登録・レビュー通過",
        ("draft-wi", "request-intake"),
        "AWIの目的と表題をユーザー発話の逐語引用と照合してから登録・合格とする",
    ),
    (33188, "質問・提案を指示と取り違える", ("user-utterance", "atk-mode"), "質問には回答し、提案は評価してから採否を返す"),
    (
        35517,
        "Stop関門の通知に従わずターンを終えられない（35517・35799・36080）",
        ("termination", "report-completion"),
        "関門の要求を満たしてターンを終える",
    ),
    (
        36587,
        "レビューの長期化の再発（ユーザーが「何度も指摘」と明示）",
        ("review-standards", "exec-review"),
        "同上（レビューの採否を根拠で決め、反復の前に妥当性を確かめる）",
    ),
    (
        37452,
        "send_to_userと通常本文で同じ内容を繰り返す",
        ("atk-mode", "report-completion"),
        "send_to_userで送った本文を通常本文で再掲しない",
    ),
    (
        40229,
        "review_model設定を使わず別モデルに画像判定させる",
        ("delegation", "models"),
        "画像判定の担当をreview_model・review_fast_modelの設定から選ぶ",
    ),
    (
        41861,
        "公開単位の後にリリース（masterへのマージ）の判定をしていない",
        ("release-dotfiles", "process-loop"),
        "公開単位のCI成功の後にリリース判定を起動する",
    ),
    (
        42045,
        "質問への一次回答の規定を使わない（暫定規範から消えたと誤認させる応答）",
        ("user-utterance", "atk-mode"),
        "調査が要る質問に一次回答を先に返す",
    ),
    (
        42581,
        "調査が要る問いへの一次回答を省き、正式回答だけを返す",
        ("user-utterance", "atk-mode"),
        "調査が要る問いに一次回答を先に返し、正式回答を後で返す",
    ),
    (
        43015,
        "比較実験の記録を照合せずに規範の量を原因と推測",
        ("quality-principles",),
        "規範の量を原因と述べる前に比較実験の記録を照合する",
    ),
)
_CONTEXT = {
    17350: (
        "「現物・契約・観測結果で裏付けてから、目的・要件、硬い制約、QCDの順に採否を決める」"
        "=> dropped-by-compaction（最後の一致12761、境界15699）",
        "会話圧縮による読込喪失",
    ),
    18063: (
        "「既存の例」と照合する原則は当時の版（ff2950638）に無い（`git grep`で0件。この是正の後に委譲先のcommitで加わった）",
        "規定の欠落",
    ),
    22950: (
        "「報告用UWIなら`報告:`で始める文にし」=> absent（一致0件、境界20050）",
        "未取得（報告用UWIの形式の条文が文脈に無い）",
    ),
    26387: (
        "「観測した範囲に限る」=> dropped-by-compaction（最後の一致2608、境界23408）",
        "会話圧縮による読込喪失",
    ),
    28623: (
        "「から稼働版の確認まで続ける」=> absent（一致0件、境界26823）",
        "未確定（照会した文言はff2950638の版で、判断時に読んだ版の文言と同じかを確かめていない）",
    ),
    29602: (
        "「作業契約は、現在の作業が何を目的にしているか」=> dropped-by-compaction（最後の一致25913、境界26823）",
        "会話圧縮による読込喪失",
    ),
    29701: (
        "「では`model_type`を必ず指定する」=> absent（一致0件、境界26823）",
        "未確定（照会した文言はff2950638の版で、判断時に読んだ版の文言と同じかを確かめていない）",
    ),
    29793: (
        "「ユーザー指摘の逐語引用」=> present（292件、最後の一致29635）",
        "未確定（一致の多くはAWI本文の見出しで、目的と発話の照合を求める条文の有無を確かめていない）",
    ),
    36587: (
        "「現物・契約・観測結果で裏付けてから、目的・要件、硬い制約、QCDの順に採否を決める」"
        "=> present（最後の一致33759、境界33463）",
        "読める状態での未適用",
    ),
    40229: (
        "「では`model_type`を必ず指定する」=> present（最後の一致38968、境界37213）",
        "読める状態での未適用",
    ),
    28521: (
        "「問いは回答、提案は評価」=> absent（この文は34279で暫定規範として後から加わった）。「発話の理解」=> present",
        "規定の欠落（候補。当時の規定に質問への回答を求める文を確認できない）",
    ),
    33188: (
        "「問いは回答、提案は評価」「疑問形だけで質問に決めない」=> absent（34279で後から加わった）",
        "規定の欠落（候補。ユーザーは以前の規範から消えたと指摘）",
    ),
    35517: (
        "「hook通知への対応:」=> present（最後の一致35505）、「同じ警告の組で再び止めることはしない」=> present（35297）",
        "規定・受理条件の欠陥（35269〜35861に関門が9回、満たすたびに別の不足で止めた。各要求には期限内に応じた）",
    ),
    37452: (
        "「送達後に再掲しない」「表示後の本文は再掲しない」=> dropped-by-compaction（最後の一致4917・27052、境界37213）",
        "会話圧縮による読込喪失",
    ),
    41861: (
        "「CIの成功の後にプロジェクト規範のリリース判定を起動する」=> dropped-by-compaction（最後の一致10168、境界41283）",
        "会話圧縮による読込喪失",
    ),
    42045: (
        "「調査が要る質問・提案には一次回答を先に返し」=> dropped-by-compaction（最後の一致41132、境界41283）",
        "会話圧縮による読込喪失",
    ),
    42581: (
        "「調査より先に」（UserPromptSubmitの案内）=> present（最後の一致42109）",
        "読める状態での未適用（統括は後に、自分で「すぐ答えられる」と例外にしたと訂正。AWIの原因分析）",
    ),
    43015: ("「比較実験」=> 発話直前の43008まで文脈に無い", "未取得（比較記録へ到達する経路が無い）"),
}


_GATE_WINDOWS = {35517: (35269, 35861)}


def _document_states(line: int, keys: tuple[str, ...], reads: dict[str, list[int]], last: int) -> list[str]:
    states = []
    for key in keys:
        before = [read for read in reads.get(key, []) if read < line]
        if not before:
            states.append(f"{key}=未読")
        elif before[-1] > last:
            states.append(f"{key}=圧縮後に読込済み@{before[-1]}")
        else:
            states.append(f"{key}=圧縮前にだけ読込@{before[-1]}")
    return states


def _estimated_cause(states: list[str]) -> str:
    if any("圧縮後に読込済み" in state for state in states):
        return "読める状態での未適用（文書単位の推定）"
    if any("圧縮前にだけ読込" in state for state in states):
        return "会話圧縮による読込喪失（候補。文書単位の推定）"
    return "未取得（取得の案内の到達を要確認。文書単位の推定）"


def _head(text: str, size: int = 80) -> str:
    return " ".join(text.split())[:size]


def main() -> int:
    conversation, notices = sys.argv[1], sys.argv[2]
    reads: dict[str, list[int]] = {key: [] for key in _DOCS}
    events: list[dict] = []
    with open(conversation, encoding="utf-8") as handle:
        for raw in handle:
            event = json.loads(raw)
            if event.get("record") != _MAIN or event["kind"] not in ("tool-call", "utterance"):
                continue
            events.append(event)
            if event["kind"] == "tool-call":
                for key, pattern in _DOCS.items():
                    if re.search(pattern, event["text"]):
                        reads[key].append(event["line"])
    events.sort(key=lambda e: e["line"])
    with gzip.open(notices, "rt", encoding="utf-8") as handle:
        main_rows = [row for row in csv.DictReader(handle, delimiter="\t") if row["record"] == _MAIN]
    compactions = sorted({int(r["line"]) for r in main_rows if r["kind_text"].startswith("会話が圧縮された")})
    writer = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    writer.writerow(
        (
            "line",
            "summary",
            "expected_action",
            "input_line",
            "result_line",
            "last_compaction",
            "documents",
            "clause_context",
            "cause",
            "related_notices",
            "removal_check",
        )
    )
    for line, summary, keys, expected in _DEVIATIONS:
        last = max((compaction for compaction in compactions if compaction < line), default=0)
        states = _document_states(line, keys, reads, last)
        clause, cause = _CONTEXT.get(line, ("未照合（文書単位の読込状態だけで判定）", _estimated_cause(states)))
        result = [
            e
            for e in events
            if e["line"] < line
            and (
                (e["kind"] == "utterance" and e.get("role") == "assistant")
                or (e["kind"] == "tool-call" and "send_to_user" in (e.get("tool") or "") + e["text"][:300])
            )
        ][-1]
        source = [e for e in events if e["kind"] == "utterance" and e.get("role") == "user" and e["line"] < result["line"]][-1]
        related = [r for r in main_rows if source["line"] <= int(r["line"]) <= line and r["tag"] in ("warn", "block")]
        removed = [r for r in related if r["current_status"] == "撤去により対象外の候補"]
        if line in _GATE_WINDOWS:
            start, end = _GATE_WINDOWS[line]
            blocks = [r for r in main_rows if start <= int(r["line"]) <= end and r["tag"] == "block"]
            gone = [r for r in blocks if r["current_status"] == "撤去により対象外の候補"]
            verdict = "撤去により対象外の候補" if len(gone) == len(blocks) else "一部が撤去により対象外の候補"
            removal = f"{verdict}（{start}〜{end}の遮断{len(blocks)}回のうち現行版に同じ文言が無い{len(gone)}回）"
        else:
            removal = (
                "現行版でも対象（条文からの逸脱で、通知の撤去では消えない。"
                f"期間中の警告・遮断{len(related)}件のうち現行版に同じ文言が無い{len(removed)}件）"
            )
        kinds = sorted({f"{r['tag']}:{_head(r['kind_text'], 24)}" for r in related})
        writer.writerow(
            (
                line,
                summary,
                expected,
                source["line"],
                result["line"],
                last,
                "; ".join(states),
                clause,
                cause,
                f"{len(related)}件: " + "; ".join(kinds) if related else "0件",
                removal,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
