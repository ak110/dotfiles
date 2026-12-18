# セッション記録の形式と照会

守る結果: 各ホストのセッション記録の所在・形式・集計典拠を統一し、二重計上や未走査範囲の誤認なしに照会できるようにする。

| ホスト | 記録の所在 | 照会での指定 |
| --- | --- | --- |
| Claude Code | `~/.claude/projects`配下（本書「Claude Codeの記録」） | `--claude-session-id <ID>`か`--transcript <絶対パス>` |
| Codex | `<CODEX_HOME>/sessions/<年>/<月>/<日>/rollout-*<thread-id>.jsonl`と`<CODEX_HOME>/archived_sessions/rollout-*<thread-id>.jsonl`（未設定時は`~/.codex`） | `--codex-thread-id <thread ID>`（優先）か一意特定した`--transcript <絶対パス>` |
| OpenCode | `XDG_DATA_HOME`（未設定時は`~/.local/share`）の`opencode/opencode.db` | `--opencode-session-id <ses_で始まるID>`（別DBは`--opencode-db`） |
| Antigravity | `~/.gemini/antigravity-cli/brain/<session_id>/.system_generated/logs/transcript_full.jsonl`（または`transcript.jsonl`） | `agents_server`起動分は`atk agents logs <session_id>` |

`agents_server`起動の委譲先は実行エンジンを問わず`atk run-script session-review-prepare -- --agents-session-id <session_id>`で登録簿から解決できる。
Claude CodeとCodexのJSON Linesは共通して`timestamp`欄を持ち、Codexの`<thread-id>`（UUID末尾5区画がthread ID）は`--codex-thread-id`で近接日・アーカイブ・全日付の順に解決される。
パス探索時は`sessions`と`archived_sessions`の両方を確認する。

```bash
atk run-script session-review-evidence -- --transcript <記録の絶対パス> --grep '(?i)last-modified' --summary-only
```

OpenCodeは読み取り専用で論理位置`line`と元の表・行ID`opencode_source`を返す。
コンパクションはClaude Codeでは`type: "system"`・`subtype: "compact_boundary"`、Codexでは`type: "compacted"`（所要時間を除く情報）として記録される。
`compactMetadata`に`trigger`・`preTokens`・`postTokens`・`durationMs`。

## Claude Codeの記録

`api-request-blob`（APIリクエスト控え）による二重計上を防ぐため、会話要素は`type`が`user`または`assistant`のレコードだけで判定する。

- 記録はメイン記録の深さ2（`<project>/<session-uuid>.jsonl`）とサブエージェント記録の深さ4に置かれ、`<project>`は開始cwdの英数字以外を`-`へ置換した名前になる。
  `<session-uuid>/subagents/agent-<agentId>.jsonl`、孫以降もフラット配置。
- メイン記録とサブエージェント記録の重複を除いて件数を確定し、サブエージェント内部イベントは深さ4の記録から取る。
  起動回数の典拠は`subagents/*.meta.json`の`agentType`・`description`・`toolUseId`・`spawnDepth`・`parentAgentId`。
- ファイル内例示を実行イベントと誤認する害を防ぐため、ツール自身の出力と読み取ったファイル本文をレコード構造で区別する。
- 文面付き`thinking`ブロックはサーバー側のナレーション要約であり、エージェント原文や拡張思考全文とは区別する。

## スキル起動の判定

一覧レコード（`attachment`型）への部分一致で誤計上する害を防ぐため、Claude Codeでは`type: "user"`の`tool_result.content`が`Launching skill: <スキル名>`と完全一致するかで判定する。
呼び出し側の`Skill` `tool_use`の`input.skill`と`input.args`で`agent-toolkit:atk-mode`配下の作業名を確かめる。

Codexには専用起動レコードがないため、`type: "response_item"`・`payload.type: "message"`・`payload.role: "user"`の`input_text.text`にスキル起動依頼プロンプト本文が含まれることだけを判定条件とし、それ以外は判定不能として扱う。
先頭の環境前置きレコードを除く。

## 暗号化された値

提供元公式ドキュメントが非解釈と明記する暗号化データの誤解析を防ぐため、次の値は有無と所在だけを扱いデコードや内部解析を実施しない。

- Claude Codeの`thinking`ブロックの`signature`および`redacted_thinking`ブロックの`data`
- Codexで`payload.type`が`reasoning`のレコードの`encrypted_content`

## 進捗更新の判別

公式ドキュメント「Thinking」の「Progress updates between tool calls」に従い、APIリクエスト`display: "updates"`の応答で非空の`thinking`ブロックを進捗更新（`narration`）と判別する。
記録に`display`値は残らないため、設定やホスト送信条件から確定できる範囲だけを判別済みとし、残りは判別不能として分けて数える。

## 集計値の典拠

### 週ごとの指標と推定費用

週次トークン消費・実行レビュー指標・推定費用は`atk run-script cost-metrics -- --since <開始日> --until <終了日>`（月曜0時起点のローカル週）を典拠とする。
`cost-metrics-coverage`と`missing_token_records`を併記する。
料金の二重計上を防ぐため、`cost-metrics-session`の次の合算規則を守る。

- Claudeは最新`type: cost-state`の`totalCostUSD`を優先する。
  後続応答と累積未記録セッションだけを同一`message.id`末尾`usage`×単価で補い、親に含まれるClaudeサブエージェント費用は重ねず別プロセス委譲先の`breakdown.delegates`だけを加える。
- Codexは`token_count.info.last_token_usage`と直前`turn_context.model`でキャッシュ読取と推論出力を1回ずつ数え、OpenCodeは`step_finish`の`tokens`を使う。
- 単価不明応答は`unknown_responses`・`unknown_tokens`・`unknown_models`に残し、単価表条件は`cost-metrics-coverage.pricing`を併記する。
  全体`estimated_usd`はnull、算出分は`known_usd`。

### 初回品質とレビューの指標

- `cost-metrics-mcp-tool-call`は週・ツール・版ごとの結果別件数、入力不正内訳、所要中央値とp95を返し、終了未記録は結果不明とし、記録が期間先頭まで残らない場合は0件とみなさない。
- レビュー指標は明示的な実装中判断記録（`excluded_judgment_count`）を除き、移管行（`transferred`）を修正なし応答率の分子から除き、`判断主体:`ラベルのない旧記録は推測せず`判断主体不明`とする。
- `cost-metrics-hook-notice`はルートと全委譲先のhook通知をルート開始週へ帰属させる。

### 証拠抽出の集計値

トークン量・リクエスト数と所要時間は`atk run-script session-review-evidence`の出力を典拠とする。
候補索引と資源全量は`bundle/review-index.jsonl`・`bundle/stats.jsonl`・`bundle/resource-usage.jsonl`から必要範囲だけを読む。
`--elapsed-until <ISO 8601>`。
`--stats`、担当別要約は`--stats --summary-only`。
二重計上と定義混同を防ぐため、同一`message.id`は最終`usage`へ集約する。
`--elapsed-until`（指定時刻まで）、`--stats`総量（最初と最後のレコード差）、`stats-tool`（並行重なりを含む秒数合計）、レーン工程時間（引き継ぎ・所有登録・検証記録の時刻差）を区別する。
委譲先の`turn_elapsed_seconds`と完了後残存を含む`elapsed_seconds`も区別して併記する。

## 複数セッションの比較結果

カタログは`--catalog-claude-project <DIR>`または`--catalog-codex-history <DIR>`に`--since`と`--observation-boundary`を添えて取得する。
`parent_record_count`・`selected_parent_count`・一致件数・`undated_match_count`（時刻不明一致）を分けて読む。
`not-found-in-root`や`record-location-unresolved`を削除証拠や期間外確定と誤認しない。
必要に応じて`--grep`や`--user-events`。

## 本文の検索

本文照会は`atk run-script session-review-evidence -- <引数>`（全量は`保存先:`の絶対パス）で目的に合う指定を選ぶ。

| 目的 | 照会 |
| --- | --- |
| 語句検索 | `--grep <正規表現>` |
| 複数固定文字列の一致数と位置 | 文字列ごとに`--fixed-string <文字列>`を個別指定（正規表現へまとめない） |
| 既知位置の本文取得 | `--detail <record>:<line>`（構造のみは`--record-schema <record>:<line>`） |
| 出所付き改善点の全行取得 | `--reported-improvements` |
| ツール呼び出し・失敗文言 | `--tool-calls`（限定は`--tool <名前> --input-regex <正規表現>`、失敗文言は`--failure-fixed-string <文字列>`） |
| 人間入力の抽出 | `--user-events`（`--user-match-fixed`・`--user-match-regex`・`--with-preceding-assistant`） |
| 特定時点のコンテキスト存在確認 | `--context-at <record>:<line> --phrase=<文字列>` |

- 記録横断の固定文字列は`rg -l -F -- '<文字列>' <ディレクトリ>`でファイル列挙してから`--transcript`へ渡す。
  リンク先本文を返す`rg -L`は使わず、単一`--transcript`専用の`--fixed-string=--help`等は`--grep`と併用しない。
- 失敗文言の横断照会は`--scan-claude-projects`か`--scan-codex-history`に`--since`・`--observation-boundary`を添える。
  件数・保存先のみ要るときは`--summary-only`、破損記録の部分取得は`--allow-partial-records`と`record-gap`確認を併用する。
