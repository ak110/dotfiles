---
name: query-session-records
user-invocable: false
description: >
  WIや投稿の書き手と使用モデルを調べる時、Claude Code・Codex・OpenCode・Antigravityのセッション記録の所在と形式を調べる時、
  `session-review-evidence`などで記録の本文を照会する時、トークン・所要時間・費用・初回品質を集計して判断の根拠にする時に使う。
---

# セッション記録の照会と集計

## 目的

必要な範囲だけを安全に照会し、記録を根拠に分析・集計する。

## 本文の検索

CodexでSSH越しに長い照会（`atk agents logs --verbose`や`atk run-script`の集計・検索など）をする時は、接続先の`atk`が全文を返す場合に備える。
接続先では期限を付けて単独で呼び、初回から手元の一時領域に`ssh`の標準出力と診断を別々の新しいファイルに保存する（`ssh <接続先> '<期限付きの照会>' > <出力> 2> <診断>`）。
直後に終了コードを確認し、保存先の案内が返ったら、接続先のそのファイルから同じ方法で本文を受け取る。
終了コード、診断、件数や末尾から完了を確かめてから全文を集計し、判断に要る行だけを会話に出す。
接続失敗や途中で切れた結果では全件の判定はできない。

WIや投稿の書き手を調べる時は、`private-notes`の`git log -p -- <WIの相対パス>`で対象の文を追加・編集した差分と保存時刻を確かめる。
UWIの`submitter_session`は回答の通知先で、委譲時は依頼元をたどった大元の会話を指すことがある。
保存時刻の前後に活動した会話を探す。
保存後も続いた会話を含めるため、検索期間は保存の少し前から現在までとし、期間中に更新されたJSONLファイルを`rg -l -F '<WIのファイル名>' <記録ファイル...>`に渡す。
既定の保存先は次のとおり。

- Claude Code: `~/.claude/projects/`の下（委譲先の`subagents/`を含む）。
- Codex: `~/.codex/sessions/`の日付階層と`~/.codex/archived_sessions/`の直下。
- Antigravity: `~/.gemini/antigravity-cli/brain/<会話ID>/.system_generated/logs/transcript_full.jsonl`（なければ同じ場所の`transcript.jsonl`）。
  隠しディレクトリの中にあるため、ファイルを直接渡す。
- OpenCode: JSONLの代わりに`~/.local/share/opencode/opencode.db`を読み取り専用で開き、保存時刻付近の`part.data`からWI名を探す。

保存に成功した操作の記録が差分と一致するか確かめる。
手元でその操作が見つからない時は、`atk config get remote_hosts`にあるホストのうち、接続と記録の閲覧が認められた所で同じ手順を使う。
調べられなかったホストは名前と理由を示す。
保存した会話から原稿の作成・修正をたどり、別担当に頼んだ場合は委譲先の記録も読む。
初稿を書いた担当、対象の文を仕上げた担当、審査担当を分け、各作業時の会話IDと記録上の使用モデルを示す。
裏付けのない項目は不明とする。

WIに残るユーザーの発話は`atk wi grep --user-text --state=all --target-repo=all`で探し、「書き手は未確認」と出た本文は、WIを開いて書き手を確かめてから使う。
このホストのClaude CodeとCodexの全会話（保管済みを含む）からユーザーの発話と確認への回答を探す時は、次を使う。
初回は全記録を読むため数分以上かかることがあり、次からは変更分だけを読む。
委譲先や非対話実行（Claude CodeのSDK、`codex exec`）に渡った指示は除き、そこでの確認への回答は残す。
一致がない時は`summary`の`scan_roots`と`unresolved-record`で検索範囲と欠落を確かめる。

```sh
atk run-script session-review-evidence -- --scan-all --user-events --user-match-fixed '<語句>'
atk run-script session-review-evidence -- --scan-all --user-events --since '<開始の時刻>'
```

語句と期間は、少なくとも一方を付ける。

発話に限らず、担当の発言・ツールの入力と結果も含めて全会話（委譲先を含む）から語句を探す時は、次を使う。
開始の時刻より後に更新された記録だけを読むので、期間を絞るほど速い。
結果の`path`と`line`が、記録のファイルと行番号を示す。

```sh
atk run-script session-review-evidence -- --scan-all --grep '<正規表現>' --since '<開始の時刻>' --observation-boundary '<終了の時刻>'
```

会話IDか担当のIDが分からない時は、次のように探す。

- 今の会話と同じルートの担当は`atk agents list`で見る。
  `--include-terminated`を付けると、未回収の結果がない終了済みの担当も会話ごとに直近10件まで加わる。
- ルートをまたいで過去の担当を探す時は、`atk info`が示す状態ディレクトリの`agents-runner/state.db`を読み取り専用で開く。
  次のSQLで担当の作成期間を絞り、役割文書名かラベルから候補を選ぶ。
  `:開始`と`:終了`には時差付きの日時（例: `2026-12-19T09:00:00+09:00`）を渡す。

```sql
SELECT a.id, a.owner_root, a.state, a.created_at,
       json_extract(a.row, '$.task_role'), json_extract(a.row, '$.label'), c.conv_id
FROM agents AS a LEFT JOIN conversations AS c ON c.agent_id = a.id
WHERE julianday(a.created_at) >= julianday(:開始)
  AND julianday(a.created_at) < julianday(:終了);
```

両表にある`conv_id`は、担当の現在の会話なら`a.conv_id`、交代前も含む登録済みの各会話なら`c.conv_id`を使う。
会話未登録の担当も`LEFT JOIN`で残り、`c.conv_id`は`NULL`になる。
`conversations`の列は`conv_id`・`agent_id`・`opening_id`だけなので、日時には`a.created_at`・`a.updated_at`を使う。

候補の依頼を`atk agents show <担当のID>`で確かめる。
担当の登録と会話の記録のどちらかが欠けた時は、調べたホスト・期間と、特定できた担当・本文まで読めた会話を分けて示す。

IDが分かれば、`atk agents logs <ID>`で記録を直接読む。
担当のID（`a2-`で始まる）は交代前の会話も含み、会話IDはその会話だけを指す。
期間を絞る`--since`（開始）と`--until`（終了）は、どちらも秒と時差を含む日時を取る（例: `2027-01-01T21:52:00+09:00`）。
応答だけを読むなら`--responses`、操作と結果も読むなら`--verbose`を足す。

Claude Code・Codexの会話IDから本文を検索・集計する時は`atk run-script session-review-evidence`を使う。
よく使う照会は次の5つで、Codexの記録は`--claude-session-id`を`--codex-thread-id`に替える。

```sh
atk run-script session-review-evidence -- --claude-session-id <ID> --user-events
atk run-script session-review-evidence -- --claude-session-id <ID> --grep '<正規表現>'
atk run-script session-review-evidence -- --claude-session-id <ID> --detail <記録>:<開始行>-<終了行>
atk run-script session-review-evidence -- --claude-session-id <ID> --detail <記録>:<行番号>
atk run-script session-review-evidence -- --claude-session-id <ID> --stats --summary-only
```

会話を通して読む時は、記録を読むコードを自分で書かず、行の範囲を渡す。
範囲の照会は1件約1000字で切り、切った行に`omitted`の印を付けるので、原文で判断する時は、印のある行を`--detail <記録>:<行番号>`で読む。
`main`はメインの記録を指し、範囲の始点は`--grep`や`--user-events`が返す行番号から決める。

全プロジェクトの会話から失敗したツール呼び出しを探す時は、開始の時刻を指定する。
結果に含まれる文言が分かれば`--failure-fixed-string '<文言>'`を足す（文言を含まない記録を読まずに済み、速い）。
Codexの記録は`--scan-codex-history ~/.codex`で探す。

```sh
atk run-script session-review-evidence -- --scan-claude-projects ~/.claude/projects --tool-calls --since '<開始の時刻>'
```

複数の会話を横断する照会は、終了の時刻（`--observation-boundary`）を省くと現在までを対象にする。

記録のファイルを直接指す時は`--transcript <絶対パス>`を使う。

`--grep`で一致した件数だけを調べる時は`--summary-only`を付ける。
本文を数件読む時は`--grep`で検索し、`保存先:`が示されたらそのファイルから必要な行だけを読む。

## 集計値の典拠

process-loopの期間の費用は`atk run-script wi-stage-costs -- period --since <時差つきの開始日時> --until <時差つきの終了日時> --table`で調べる。
これに入らない対話などの会話も含む1台分の費用は、`atk run-script cost-metrics -- --since <開始日> --until <終了日>`で調べる（週はローカルの月曜0時起点）。
process-loopが2か所以上で動く時は、別の場所で同じ期間を`period --summary`で集計したJSONを`--remote`に渡して合計する（1か所だけの値を全体の値として答えない）。
個別のトークンと所要時間は`atk run-script session-review-evidence -- --transcript <記録の絶対パス> --stats`で調べる。
実支払額とAPI単価換算の見積額は分ける。

### スキル起動の判定

一覧への掲載だけでは既読とせず、スキルや役割文書を読んだツール（`Skill`や定義ファイルへの`Read`）の成功記録で判定する。

### 初回品質とレビューの指標

初回実装でのレビュー合格率や手戻り回数を集計する時は、実際に完了した`atk wi`操作・レビュー結果・修正往復をセッションIDと記録行番号に紐付けて確かめ、特定できない属性は`unknown`とする。

## 暗号化された値

記録は直接書き換えない。
秘匿値・認証トークンや`encrypted_content`等の暗号化フィールドは復号・解析・転記しない。
