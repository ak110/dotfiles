# 委譲の起動

委譲元が手段と`mode`を選び、委譲先が他から得られない入力を確かめてそろえて`start`を発行し、委譲先が目的・権限・完了の条件を誤らずに着手できるようにする。

## 実行手段

標準は`agents_server`の`start`で起動し、`atk agents wait`で終了を観測する。
役割文書がある作業は`task`、それ以外は`start`の`mode`の説明から作業に合う`mode`を選ぶ。
軽量起動（`explore`・`shell`・`write`とそれらを宣言した役割の`task`）にはプロジェクトの規範が届かないため、要る指示は依頼文で渡す。

- Claude Codeの`Agent`ツールとCodexの`spawn_agent`を使うのは、次の時に限る。
  `agents_server`のMCPツールを呼べない時（切り替えた工程、本来のengine・モデル・effort、理由を報告する）、どの`mode`でも候補のエンジンで同等の結果を得られない専用のagent定義を使う時、ユーザーの明示がある時、本書「会話を引き継ぐ委譲」でforkを選んだ時である。
  依頼文には`agent-toolkit:delegate/references/subagent.md`と役割文書の絶対パスを書き、役割文書を指定する時は会話を引き継がない形（Codexでは`fork_turns: "none"`）で起動する。
- Claude Codeの組み込みの`web-fetch`は、直接の`WebFetch`を持たない会話でWebページを読む標準の手段とする。
- 認可の範囲でCodex CLIを直接使う時は`agent-toolkit:delegate/references/delegation-recovery.md`の非対話の直接起動に従う。

### 会話を引き継ぐ委譲

独立コンテキストレビューは会話を引き継がず、原要求と成果物を渡す。
それ以外で`agents_server`の代わりにforkを選ぶ前に、`agent-toolkit:delegate/references/delegation-recovery.md`「会話を引き継ぐ起動」の適用条件を全て満たすか確かめる。

## 送信

`start`の前に、対象、読み書きの権限、完了の条件、返却で受け取る観測値を確定し、未回答の確認や未反映の指摘を先に解く。
入力の実在と、比較の基準・PATH上のコマンド・plugin配下の資源のバージョンが前提と一致することを確かめ（役割の起動ではサーバーが確かめる）、解けなければ起動を見送って不足と観測値を報告する。

- 依頼文は`agent-toolkit:delegate/references/delegation-prompt.md`、工程は`agent-toolkit:delegate/references/model-settings.md`「工程別モデル設定」で決める。
  書き込みの主体はdelegateスキルの「作業ツリーの保護」で決める。
- 自由本文の`delegate`には、セッションのmanaged-temp直下の現行の`work-contract.md`（無ければwork-contractの手順で先に記録する）を`whole_contract_path`で渡す。
- パスは絶対パスで書き、コマンドの出力は全量をmanaged-tempへ保存して渡す。
  別の主体が変えうる値（統合先の先端OID、rebaseの起点など）は取得の手段と時点を添え、使う直前に取り直させる。
  孫の終了をフォアグラウンドで見る委譲先には、孫の起動手段と公開の待機機能（`atk agents wait`、Codexの`wait_agent`）を組で渡す。
- 配布前から従うルールのうち担当に適用する項目を届ける。
  作業全体の記録が自動で届かない委譲（軽量起動、ホスト組み込み）では該当項目だけを依頼文に入れ、役割の起動では未宣言の入力名を足さず、稼働中の担当へは再読通知か変わった項目が分かる追送で届ける。

引数はMCPツールのスキーマで確かめて`start`を1回発行する。
Claude Codeの起動形とhookは`agent-toolkit:host-claude-code/references/launch-and-permissions.md`と`agent-toolkit:host-claude-code`「ツールの入出力」に従う。
Codexの起動はhost-codexの`start_submit`と`start_status`に従う。

### `<役割名>.parent.md`を持つ委譲の起動

呼び出し元の起動契約（共有の`<役割名>.parent.md`か、呼び出し元の手順書へ統合された契約）がある委譲は、前提、入力値の決め方、受領と検収をその契約に従う。
入力名と説明は相手の`<役割名>.subagent.md`を開かずに得る。
要求JSON`{"kind": "inputs", "subagent_md_path": "<役割名>"}`を`atk run-script delegation-prompt -- --input <要求JSONの絶対パス>`へ渡す。
`start`には契約が定める`cwd`、役割名の`subagent_md_path`、名前付きの入力の`extra_params`を渡し、`mode`は渡さず、`model_type`と`whole_contract_path`は契約が案内する時だけ渡す。
`extra_params`の値にも依頼文と同じ扱い（`未検証`の明記、`forwarded-user-input`の標識、絶対パス）を適用し、宣言の無い入力名は加えない。

### 軽量の起動

自己完結した1回の入力と返却で終わる作業に使い、スキルの手順を要する作業は`task`か`delegate`へ回す。
届かないプロジェクト固有の指示と出力の保持の指定は依頼文（`shell`では`summary_policy`）に入れる。
`shell`と`write`の書き込み先は生成物も含めて他の担当と重ねず、`explore`の結果は`agent_message_path`（参照を終えるまで残す）と一次資料の絶対パスを分けて後続へ渡す。

### 日本語の文面の書き直し

起草した担当が事実を含む下書きを書き、`write`の担当に書き直しだけを委ねて、意味を保ったまま読みやすい文面を得る。
対象は`agent-toolkit:delegate/references/model-settings.md`「工程別モデル設定」の手順3で決める。

1. 下書きと、想定読者・求める判断や行動・根拠付きの必須事項・書かないことのメモを用意する。
   `model_type`を省いた`start(mode=write)`へ、`cwd`（作業ツリー外の既存の一時ディレクトリ）、下書き、メモ、`cwd`内の出力ファイル1つ、文章規範の絶対パスを渡す。
   文章規範は`~/.gemini/antigravity-cli/skills/japanese-tech-writing/SKILL.md`とする。
   無ければ`agent-basics:writing-standards/references/writing.md`と`agent-basics:writing-standards/references/tone-examples.md`とする。
   規範を先に読み、事実を足さず、主張・数値・識別子・コマンド・条件・確度・逐語引用・リンク・コードを保ち、出力先だけに書くよう頼む。
2. 返った文面を下書きと`agent-basics:review-standards/references/review-only-criteria.md`「読解と意味の保持」で比べ、意味が変わった箇所は起草した担当が戻す。
3. 文章チェックと独立コンテキストレビュー（外部への文面は`agent-toolkit:review-external-writes`、エンドユーザー向けの文書は実行レビュー）へ進み、投稿の認可は別に確かめる。
4. 候補が使えない時や手順2に適合させられない時は、下書きで手順3へ進み、省いた理由を報告に残す。

## 実機の観測だけを目的とする起動

実機の確認・対照実験・識別子の観測だけのために起動する時も作業に合う工程設定を使い、共有状態は`agent-basics:writing-standards/references/investigation.md`「エージェントCLIを検証で起動する時の隔離」に従って隔離する。

- `agents_server`: 起動そのものの検証でない限り`explore`か`shell`にする。
- Claude CodeのCLI: `--no-session-persistence --setting-sources "" --tools "" --strict-mcp-config --disable-slash-commands --system-prompt <文>`を付ける。
  プロンプトは`--`の後ろに置く（`--tools ""`が後続を値として取る）。
  `--bare`はOAuthの認証を読まない。
- CodexのCLI: `--ignore-user-config --ignore-rules`（記録が不要なら`--ephemeral`も）を付け、`codex exec`はChatGPTの認証で系列名`luna`を拒否するので完全なIDを指定する。
