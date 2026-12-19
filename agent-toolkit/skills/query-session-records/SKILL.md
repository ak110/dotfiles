---
name: query-session-records
user-invocable: false
description: >
  Claude Code・Codex・OpenCode・Antigravityのセッション記録の所在と形式を調べる時、
  `session-review-evidence`などで記録の本文を照会する時、トークン・所要時間・費用・初回品質を集計して判断の根拠にする時に使う。
---

# セッション記録の照会と集計

## 目的

各ホスト（Claude Code・Codex・OpenCode・Antigravity）のセッション記録を安全かつ省コンテキストに照会し、事実と典拠に基づく分析・集計する。
記録の形式・検索コマンド・集計典拠の詳細は`agent-toolkit:query-session-records/references/session-records.md`を参照する。

## 主な手順

1. **記録の特定と部分照会**: セッションIDまたは`agents_server`登録簿から記録パスを特定し、`atk run-script session-review-evidence`（または`atk agents logs`）で必要な範囲だけを検索・抽出する。
2. **トークン・所要時間・費用の集計**: 期間集計は`atk run-script cost-metrics`、個別セッション統計は`session-review-evidence -- --stats`を典拠とし、実支払額とAPI単価換算の見積額を混同しない。

### 初回品質とレビューの指標

初回実装でのレビュー合格率や手戻り回数を集計する時は、記録上で実際に完了した`atk wi`操作・レビュー結果・修正往復をセッションIDと記録行番号付きで照合し、特定できない属性は推測せず`unknown`として扱う。

## 注意点

- 巨大なJSONL記録を標準出力へ全量ダンプしたり無制限の全文grepをかけたりせず、必ず件数制限や要約オプションを使う。
- 記録内の秘匿値や暗号化フィールドを復号・転記しない。
