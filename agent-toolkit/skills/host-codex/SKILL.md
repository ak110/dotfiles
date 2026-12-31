---
name: host-codex
user-invocable: false
description: >
  Codexで動いている時に使う。Codexの命令階層・ツール名の読み替え・権限と、共通の手順との違いを扱う。
---

# Codexホスト固有の扱い

## 目的

Codexのパス解決、ツール名、待機、出力上限の違いに合わせ、Claude Codeと共通の品質基準で作業を完遂する。

## 主な手順

### Codexのプラグインルート解決

委譲の起動の本文が指定する絶対パス、起動通知のルート、同じ導入済みのバージョンの保持値の順で選ぶ。
`skills/`の実在を確かめ、内部資源も同じバージョンから読む。
未確定なら導入元を`codex plugin marketplace list --json`で特定し、次の照会で有効状態とバージョンを確かめる。

```sh
set -o pipefail
codex plugin list --json --marketplace "$MARKETPLACE" |
  jq '.installed[] | select(.name == "agent-toolkit" or .name == "agent-basics") | {marketplaceName,name,version,enabled}'
```

`agent-toolkit`を一意に特定し、`<CODEX_HOMEまたは~/.codex>/plugins/cache/<marketplaceName>/<name>/<version>`を使う。
不明ならバージョンを推測せず、診断を残し認可内で修復する。

### agent-basicsの資源解決

起動の本文の`agent-basics plugin root`を優先する。
なければ同じ開発ツリーの隣の`agent-basics`か、前節の同じ導入元で有効な`agent-basics`のバージョンを一意に特定し、`skills/`を確認する。
バージョンの混在を防ぐため両ルートは別々に保持する。

### Claude Code向けに配置された規範の読込

メインと組み込み委譲先は作業前と圧縮後に、次の実在する規範を同一実体ごとに1回読む。
不在と権限エラー・リンク切れを区別し、読めなかった規範と診断を報告する。

- `~/.claude/CLAUDE.md`と`~/.claude/rules/*.local.md`
- 作業ディレクトリからルートまでの`CLAUDE.local.md`、同階層に`AGENTS.md`がない場合の`CLAUDE.md`
- 対象worktreeの`.claude/rules/`と`.claude/skills/`・`.agents/skills/`のうち該当する規範

### 第三者への作用と認可

Codexの全担当は、第三者の個人・システム・サービス・リポジトリに、依頼・WI・成立済み承認の範囲を超えて作用する前に、対象と操作を示してユーザーの明示承認を得る。
第三者への作用には、送信・投稿・PRやIssueの作成・コード提供・アカウント作成・認証試行・脆弱性検証などが該当し、公開資料の閲覧は除く。
第三者に当たるか（所有者が不明な対象の扱いを含む）と承認の要否は、`agent-toolkit:confirm-with-user/SKILL.md`「認可を要する操作」「承認源と適用範囲」で判定する。
委譲先は委譲元へ返す。
推測・自動応答・対象不明の継続指示は承認として扱わず、ユーザー認可で第三者の拒否を覆さない。

発信や貢献はユーザーの既存の身元で内容と目的を開示する。
信用を損ねる架空の身元・なりすまし・無断のアカウント作成・2FAやCAPTCHAの回避・信頼獲得目的の先行貢献や支持表明は行わない。

### ツール名の読み替え

共通手順書にあるClaude Codeのツール名（`Read`・`Edit`・`Write`・`Grep`・`Glob`・`Bash`・`AskUserQuestion`）は、Codexの対応手段（ファイル読取・`apply_patch`・`exec_command`・対話応答など）へ読み替える。

### agents_serverの二層待機

`atk agents wait --root-session-id <ROOT_SESSION_ID>`等の長時間待機が途中終了（終了コード3等）したら完了まで待機を継続し、委譲先を放置してターンを終えない。

### サンドボックス環境での`atk`実行

サンドボックスが`workspace-write`だと、シェルの`atk`は`uv`のキャッシュと状態ディレクトリへ書き込めないため、コマンド実行ツールの権限昇格で承認を求め、サンドボックスの外で実行する。
承認を求めない設定（`approval_policy`が`never`）との組では昇格できないため、委譲はMCPの`agents_server`の`atk_agents`で行う。
手順書の`atk agents <引数>`を、1つの引数を1つの要素にした`args`と、作業ディレクトリの`cwd`で渡す（終了コードと出力は同じ）。

## 注意点

### Codex固有の入出力

MCPツールが起動直後に見つからなければ別の`functions.exec`で`ALL_TOOLS`を再照会し、一覧への掲載と実際の呼出可否を区別する。
二重起動を防ぐため、出力と共に`exit_code`と識別子を保ち、外側の`cell_id`は`functions.wait`、内側の`session_id`は`write_stdin`で同じ実行を回収する。

並行して進める仕事がなく、いずれ終わるコマンドは、起動から終了までを1つのセルで済ませ、別の応答で`write_stdin`を呼ばない。
`exec_command`は、指定がなければ約10秒、指定しても最長30秒で、終わっていないコマンドの`session_id`だけを返す。
起動には、終了まで`write_stdin`（1回300,000が上限）を繰り返す次の関数を使い、`store`に置いて使い回す関数もこの形にする。

```js
async cmd=>{let r=await tools.exec_command({cmd,yield_time_ms:30000,max_output_tokens:20000});text(r);while(r.session_id){r=await tools.write_stdin({session_id:r.session_id,chars:"",yield_time_ms:300000,max_output_tokens:20000});text(r)}}
```

- 外側のセルは、指定しなければ約30秒で戻る。
  30秒を超えうるコマンドか、長い出力が見込まれる時は、1行目に`// @exec: {"yield_time_ms":4510000,"max_output_tokens":20000}`を置く。
- `yield_time_ms`の単位はミリ秒で、`1`〜`1000`のような短い値では、結果のない応答と確認のターンが繰り返される。
- 追送などで`cell_id`だけが返ったら、届いた内容を処理してから、`functions.wait`に、完了の見込みより長い`yield_time_ms`を省略せずに渡して同じセルの続きを待つ。

ほかの入出力では次に従う。

- パッチ適用やファイル書込では文字コード（UTF-8）と改行コード（原則LF、`.ps1`等は規約準拠）を保つ。
- `atk agents-exit-session`による自己終了は、親への返却や保存がすべて完了した後に呼び出す。

### 出力の上限と省略時の取り直し

- 関数や設定の局所調査では、まず定義と参照を検索し、判断に関わる分岐や呼び出し元まで本文を読む。
- 同じバージョンの本文が会話に残っていれば使い、確かめ直す箇所と変更分だけを読む。
  省略や圧縮で欠けた本文は取り直し、全文確認を求める手順では全文を読む。
- 1セルの目安は短い資料・コマンド出力を計2〜3件、長い資料は1区間とする。
  複数をまとめる時と、長い出力が見込まれる時は、内側の`exec_command`と外側の`functions.exec`の`max_output_tokens`を両方とも20,000にする（既定は10,000トークン）。
  外側はセルの1行目に`// @exec: {"max_output_tokens":20000}`と書く。
  20,000も超える時は、行の範囲かセルを分ける。
- ツール出力が上限で省略された場合、状態を変えるコマンドは再実行せず、保存された出力か照会のコマンドで結果を確かめる。
  読み取りは、元の量が20,000トークン以下で全体が要るならそのコマンドだけを内外とも20,000で1回取り直し、それ以外は資料の行数を別に確かめて欠けた範囲だけを取る。
  警告が示す行数はセルが返した値の行数で、元の資料の行数ではない。

### 容量の区切りでの処置

process-loopのオーケストレーターは容量の通知かスーパーバイザーの伝言を受けて交代する。
それ以外はホストの自動圧縮後も同じ会話で続ける。
圧縮のために別のApp Serverを起動して現在の会話へつなぎ直さない。
