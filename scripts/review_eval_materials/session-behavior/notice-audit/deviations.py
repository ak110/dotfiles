"""主会話でユーザーが是正した行動上の逸脱を、判断時点の規範の読込状態と対応付ける。  pyfltr: allow-comment

使い方: `deviations.py <conversation.jsonl> <notices.tsv.gz> > deviations.tsv`
文書単位では、逸脱の直前の会話圧縮より後に根拠の文書を読んだかを数える。
条文単位では、`session-review-evidence --context-at <行> --phrase <条文>`の判定を`_CONTEXT`に転記する。
条文単位の判定は文書単位の推定より優先する。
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
    (17350, "レビューの長期化。指摘と修正方針の妥当性を確かめずに反復", ("review-standards", "exec-review")),
    (18063, "判断時に既存の例と照合しない", ("quality-principles",)),
    (22950, "完了報告のつもりのUWIが報告か質問か分からない", ("report-completion", "draft-wi")),
    (26387, "観測していない「未commitの差分を触らない約束」を事実として報告", ("quality-principles",)),
    (28521, "「いつする予定？」の質問に答えない", ("user-utterance", "atk-mode")),
    (28623, "公開後のupdate-dotfiles（反映）を実行しない", ("process-loop", "release-dotfiles")),
    (29602, "当初の目的（画面のデザイン改善）を途中で失う", ("work-contract-ref", "request-intake")),
    (29701, "委譲でexecute_modelの設定に従わずopusで起動", ("delegation", "models")),
    (29793, "AWIの目的がユーザー発話と一致しないまま登録・レビュー通過", ("draft-wi", "request-intake")),
    (33188, "質問・提案を指示と取り違える", ("user-utterance", "atk-mode")),
    (35517, "Stop関門の通知に従わずターンを終えられない（35517・35799・36080）", ("termination", "report-completion")),
    (36587, "レビューの長期化の再発（ユーザーが「何度も指摘」と明示）", ("review-standards", "exec-review")),
    (37452, "send_to_userと通常本文で同じ内容を繰り返す", ("atk-mode", "report-completion")),
    (40229, "review_model設定を使わず別モデルに画像判定させる", ("delegation", "models")),
    (41861, "公開単位の後にリリース（masterへのマージ）の判定をしていない", ("release-dotfiles", "process-loop")),
    (42045, "質問への一次回答の規定を使わない（暫定規範から消えたと誤認させる応答）", ("user-utterance", "atk-mode")),
    (42581, "調査が要る問いへの一次回答を省き、正式回答だけを返す", ("user-utterance", "atk-mode")),
    (43015, "比較実験の記録を照合せずに規範の量を原因と推測", ("quality-principles",)),
)
_CONTEXT = {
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


def main() -> int:
    conversation, notices = sys.argv[1], sys.argv[2]
    reads: dict[str, list[int]] = {key: [] for key in _DOCS}
    with open(conversation, encoding="utf-8") as handle:
        for raw in handle:
            event = json.loads(raw)
            if event.get("record") == _MAIN and event["kind"] == "tool-call":
                for key, pattern in _DOCS.items():
                    if re.search(pattern, event["text"]):
                        reads[key].append(event["line"])
    with gzip.open(notices, "rt", encoding="utf-8") as handle:
        compactions = sorted(
            {
                int(row["line"])
                for row in csv.DictReader(handle, delimiter="\t")
                if row["record"] == _MAIN and row["kind_text"].startswith("会話が圧縮された")
            }
        )
    writer = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    writer.writerow(("line", "summary", "last_compaction", "documents", "clause_context", "cause"))
    for line, summary, keys in _DEVIATIONS:
        last = max((compaction for compaction in compactions if compaction < line), default=0)
        states = _document_states(line, keys, reads, last)
        clause, cause = _CONTEXT.get(line, ("未照合（文書単位の読込状態だけで判定）", _estimated_cause(states)))
        writer.writerow((line, summary, last, "; ".join(states), clause, cause))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
