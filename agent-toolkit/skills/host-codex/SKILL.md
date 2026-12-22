---
name: host-codex
user-invocable: false
description: >
  Codexで動いている時に使う。Codexの命令階層・ツール名の読み替え・権限と、共通の手順との違いを扱う。
---

# Codexホスト固有の扱い

## 目的

Codex環境でのプラグイン資源パス解決、ツール名の読み替え、二層待機、出力上限への対処を統一し、Claude Codeと共通の品質基準で作業を完遂する。

## 主な手順

### Codexホスト契約の適用

Codexで稼働しているセッション（メインおよび`agents_server`委譲先）では、共通スキルに加えて本書のパス解決とツール読み替えを適用する。

### Codexのplugin root解決

委譲の起動本文が指定する絶対パス、起動通知のroot、同じ導入版の保持値の順で選ぶ。
`skills/`の実在を確かめ、内部資源も同じ版から読む。
未確定なら導入元を`codex plugin marketplace list --json`で特定し、次の照会で有効状態と版を確かめる。

```sh
set -o pipefail
codex plugin list --json --marketplace "$MARKETPLACE" |
  jq '.installed[] | select(.name == "agent-toolkit" or .name == "agent-basics") | {marketplaceName,name,version,enabled}'
```

`agent-toolkit`を一意に特定し、`<CODEX_HOMEまたは~/.codex>/plugins/cache/<marketplaceName>/<name>/<version>`を使う。
不明なら版を推測せず、診断を残し認可内で修復する。

### agent-basicsの資源解決

起動本文の`agent-basics plugin root`を優先する。
なければ同じ開発ツリーの隣の`agent-basics`か、前節の同じ導入元で有効な`agent-basics`の版を一意に特定し、`skills/`を確認する。
版の混在を防ぐため両rootは別々に保持する。

### Claude Code向けに配置された規範の読込

メインと組み込み委譲先は作業前と圧縮後に、次の実在する規範を同一実体ごとに1回読む。
不在と権限エラー・リンク切れを区別し、読めなかった規範と診断を報告する。

- `~/.claude/CLAUDE.md`と`~/.claude/rules/*.local.md`
- 作業ディレクトリからルートまでの`CLAUDE.local.md`、同階層に`AGENTS.md`がない場合の`CLAUDE.md`
- 対象worktreeの`.claude/rules/`と`.claude/skills/`・`.agents/skills/`のうち該当する規範

### 第三者への作用と認可

Codexの全担当は、第三者の個人・システム・サービス・リポジトリ（第三者のものか不明な対象を含む）に、依頼・WI・成立済み承認の範囲を超えて作用する前に、対象と操作を示してユーザーの明示承認を得る。
第三者への作用には、送信・投稿・PRやIssueの作成・コード提供・アカウント作成・認証試行・脆弱性検証などが該当し、公開資料の閲覧は除く。
ユーザーが管理し、エージェントに編集や運用を任せているシステムは第三者に当たらず、承認の要否は`agent-toolkit:confirm-with-user/SKILL.md`「認可を要する操作」「承認源と適用範囲」で判定する。
委譲先は委譲元へ返す。
推測・自動応答・対象不明の継続指示は承認に数えず、ユーザー認可で第三者の拒否を覆さない。

発信や貢献はユーザーの既存の身元で内容と目的を開示する。
信用を損ねる架空の身元・なりすまし・無断のアカウント作成・2FAやCAPTCHAの回避・信頼獲得目的の先行貢献や支持表明は行わない。

### ツール名の読み替え

共通手順書にあるClaude Codeのツール名（`Read`・`Edit`・`Write`・`Grep`・`Glob`・`Bash`・`AskUserQuestion`）は、Codexが備える対応手段（ファイル読取・パッチ適用`apply_patch`・シェル実行`exec_command`・対話応答など）へ読み替えて実行する。

### agents_serverの二層待機

Codexのコマンド実行ツールで`atk agents wait --root-session-id <ROOT_SESSION_ID>`等の長時間待機する時は、シェル起動と追加待機の二層構造に合わせて待機が途中終了（終了コード3等）したら完了まで待機を継続し、委譲先を放置してターンを終えない。

## 注意点

### Codex固有の入出力

MCPツールが起動直後に見つからなければ別の`functions.exec`で`ALL_TOOLS`を再照会し、一覧への掲載と実際の呼出可否を区別する。
二重起動を防ぐため、出力と共に`exit_code`と識別子を保ち、外側の`cell_id`は`functions.wait`、内側の`session_id`は`write_stdin`で同じ実行を回収する。

- パッチ適用やファイル書込では文字コード（UTF-8）と改行コード（原則LF、`.ps1`等は規約準拠）を変えないよう確認し、非対話CLI起動時は標準入力待ちで固まらないよう配慮する。
- `atk agents-exit-session`による自己終了が必要なセッションでは、親への返却や保存がすべて完了した後に呼び出す。

### 出力の上限と省略時の取り直し

- 関数や設定の局所調査では、まず定義と参照を検索し、判断に関わる分岐や呼び出し元まで本文を読む。
  検索結果だけでは読んだことにしない。
- 同じ版の本文が会話に残っていれば使い、確かめ直す箇所だけ行範囲で読む。
  変更の可能性があれば差分か本文を照合する。
  省略や圧縮で欠けた本文は取り直し、全文確認を求める手順では全文を読む。
- ツール出力が上限で省略された場合は、推測で補わず行範囲指定や`session-review-evidence`・一時ファイル保存を使って必要な箇所を正確に取り直す。

### 容量の区切りでの処置

- コンテキスト容量の上限が近づいた時は、無理に抱え込まず引き継ぎ記録（または4,000文字以内の作業契約）へ到達点と残作業を簡潔に書き残し、継続または交代へ引き継ぐ。

process-loopのオーケストレーターは容量の通知かスーパーバイザーの伝言を受けて交代する。
それ以外はホストの自動圧縮後も同じ会話で続ける。
圧縮のために別のApp Serverを起動して現在の会話へつなぎ直さない。
