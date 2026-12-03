# 監査記録: 2026年11月22日までの規範の点検

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## 規範の点検記録

各記録の資料名は、2026年11月30日のスキル再構成の後の所在へ書き換えた。
照合時の所在は`agent-toolkit/skills/atk-mode/`の`playbooks/`・`references/`と`agent-basics/skills/writing-standards/references/`であり、行番号は照合時の位置を示す。

点検を実施するたびに、実施日の小見出しで記録を加える。

### 2026年11月11日

2026年11月11日、公式ガイド「Prompting Claude Fable 5.2」を基準に、`agent-toolkit:refine-prompt/SKILL.md`の「文書の点検」を規範全体へ1回実施した。
この記録は`.claude/skills/edit-dotfiles-norms/references/model-host-audit.md`が点検の要否の判定に使う。

- 基準にしたモデルID: `claude-fable-5-2`
- 基準にしたガイド: [Prompting Claude Fable 5.2](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-fable-5-2)と、`agent-basics/skills/agent-document-standards/references/agent-documents-additions.md`「見直す契機と点検観点」
- ホストで確認したバージョン: Claude Code 2.1.322、codex-cli 0.167.1
- 対象のコミット: 2026年11月10日のdevelopからmasterへのマージcommit（`6ec5050fa`）の本文
- 対象: 572ファイル
  - `agent-toolkit/share/rules/`の常時規範8
  - `agent-toolkit/skills/`と`agent-basics/skills/`のスキル本体21、references 481、生成物19
  - エージェントへ返す通知文を定義するhookのソース41
  - `agents_server`の利用説明2
- 1段階目（観点ごとの検索と一致箇所の読み取り）の判定: 提案あり40、該当なし513、生成物19、本文を読まないと判定できないファイル0
- 2段階目（通読）: 常時規範8ファイルに限る
- 提案: 63件（1段階目41件、2段階目22件）で、採否は未決定である
- 点検対象の規範への編集: なし
- 提案一覧: 全63件の対象、引用、根拠をそろえた原稿は再取得できておらず、本記録の集計だけでは個々の提案の採否を再判定できない（2026年11月14日の再確認では、保存先の一時領域が存在しなかった）
  - 保存された実行・レビュー記録には集計と原稿の一部があるが、本文の永続化時の省略がある
  - 元の一時領域がなくなった操作と理由は未確認である

評価を担当したのは`gpt-6.1-sol`の担当であり、Claude Fable 5.2自身による評価と、追加指示の無いモデルとの比較は実施していない。
提案が挙げる行動への影響は、この点検では検証していない。

### 2026年11月14日

GPT-6.1 Solを対象として、常時規範、両プラグインの資料、hook通知の生成元を点検した。
点検する規範の本文は、2.258.6の公開後のコミット（`b6af4c7d9`）に固定した。

- 基準モデル: `gpt-6.1-sol`
- 一次資料: [GPT-6.1 Solモデル情報](https://developers.openai.com/api/docs/models/gpt-6.1-sol)と[Using GPT-6](https://developers.openai.com/api/docs/guides/latest-model#gpt-61-sol)
- 確認したホストのバージョン: Claude Code 2.1.323、codex-cli 0.167.2
- 対象: 633ファイル
  - 常時・役割規範8、agent-basics資料225、agent-toolkit資料305
  - Python hook候補ソース86、Function hooks候補ソース9
- 一次走査: 提案あり91、該当なし482、独立通読で判断する対象60
  - 各対象の検索結果と該当文脈を記録した
- 独立通読: 常時規範8と疑義のある対象を合わせた123ファイル
  - 一次走査と別の担当が20・68・35ファイルを読んだ
- 実行モデル: 一次走査はSolのlow・mediumでの未完遂を回復し、highで全対象の結果を取得した
  - 独立通読の待機結果はSolで、物理記録のidentityは未確認である
- 提案: 一次走査では91ファイルに候補があり、独立通読では16件を挙げた
  - 両段階の候補は重なるため加算しない
  - 採否は未決定である
- 対象規範への編集: 公式資料への参照追加と本記録だけ
  - 監査提案の適用は含めない
- 提案一覧と対象別判定の保存先: [Sol監査の判定と提案](audit-sol-2026-11-14.json)
  - 対象633件の判定、一次提案91ファイル、独立通読の提案16件と根拠を保存した
  - 作業用記録の保持期限後も、この記録と同じコミットから取得できる

Using GPT-6の挙動説明はAstraの観測であり、Solでの実証と区別した。
Solによる変更前・変更後・追加指示なしの比較は実施していない。
提案が挙げる費用や挙動への効果は未試行の仮説である。
hook候補の件数とソース容量は、実際に配送される通知本文の量を表さない。

再点検では同じ対象コミットから両プラグインのスキル・references、常時規範、hook生成元を列挙する。
観点別検索で該当文脈を確認し、常時規範と判定を保留した対象を別担当が通読する。
対象別の判定集合と列挙集合を照合し、提案の採否と実モデルでの効果検証は別工程へ渡す。

### 2026年11月15日

Claude Opus 5.5の公式ガイドと、Claude Code 2.1.322から2.1.323、codex-cli 0.167.1から0.167.2への変更を基準に点検した。
対象の規範はコミット`147fbe3fdbcb5eafcbf6f6311f9419228eb5b3dd`で固定した。

- 基準モデル: `claude-opus-5-5`
- 一次資料: [Prompting Claude Opus 5.5](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-opus-5-5)、[Claude Code変更履歴](https://raw.githubusercontent.com/anthropics/claude-code/refs/heads/main/CHANGELOG.md)、[Codex v0.167.2](https://github.com/openai/codex/releases/tag/rust-v0.167.2)
- 実行ホストで観測したバージョン: Claude Code 2.1.325、codex-cli 0.169.0
  - 点検した変更は、節の冒頭に挙げたClaude CodeとCodexの更新範囲に限った。
- 一次走査: 規範文書524と通知生成側97の計621ファイル
  - 固定文字列14語による候補はR 270、P 10、一致なしN 341だった。
  - 独立担当が候補280ファイルの一致文脈を確認し、一般的な権限・所有権・復元や部分一致を区別した。
- 独立通読: 常時規範8を含む38ファイル
  - 最初の18と追加20を同じ担当が通読した。
  - 一次Nの全文通読と全621本文の通読は実施していない。
- 評価モデル: `gpt-6.1-sol`、最終返却のeffortはmedium
  - Opus 5.5自身の評価と、実ホスト機能の試行は実施していない。
- 提案3件: effort入力の説明の不整合、モデル間のeffort校正、Codex常時配送の条件付き操作例の分離
  - 提案の採否と規範への適用は行っていない。
  - 変更前・変更後・文書なしの比較、費用と品質の改善は未試行である。
- 提案一覧と全対象の判定: [Opus 5.5・ホスト更新の点検結果](audit-opus55-hosts-2026-11-15.json)。

Code Modeはopt-inであり、通常運用へ一律適用する提案はしていない。
hookのheartbeatは処理の終了を保証しない。
Codexの対象変更はVertex AIへのツール更新の送信方式であり、全ホストのツール入力契約の変更とは扱わなかった。
検索語の一致なしは概念の不在を保証せず、通知生成側の容量は実際の配送量と区別する。

### 2026年11月22日: Codex 0.168.0〜0.169.0

[0.168.0の公式変更履歴](https://github.com/openai/codex/releases/tag/rust-v0.168.0)と[0.169.0の公式変更履歴](https://github.com/openai/codex/releases/tag/rust-v0.169.0)を使い、コミット `e61ed45d422a346cfc4baff78061d0e19a10bc29` の規範と通知の生成元を点検した。
`host-codex.md`「資料の読取」「Codexホスト契約の適用」、委譲の復旧、作業契約と圧縮復元の説明を、変更点と比べた。

| 対象 | 判定 |
| --- | --- |
| 後続・途中入力 | 起動と送信、ホストによる配送、終了を別々に確認する既存手順を維持する |
| 出力の保持とCode Modeの既定切り詰め | 保存の有無と本文の受信範囲は別に確認する。部分取得と分割再取得の手順を維持する |
| 親専用の能力、準備済みMCP | 子のツールと権限は子側の実行環境で確認する。準備済みの呼び出しも同じ扱いとする |
| `features.multi_agent` | 検索した配布設定・規範に旧キーの指定は見つからなかった。既存設定を案内する時の無効化キーは `agents.enabled` |
| 未信頼の作業ディレクトリ | 提案: `codex exec` ではsandbox設定とプロジェクトの信頼を区別する。未信頼時はプロジェクト設定とMCPが無効で、`--trust` は信頼を保存する操作 |
| 承認済み計画の引き渡し、中断と取消 | ホストが失敗時に元のセッションを保つ修正と、作業契約・引き継ぎ記録の検収は別。中断結果は操作した識別子で確認する |

提案の採否と規範の変更は行っていない。
評価は指定された変更と関連文書・生成元の固定文字列検索に限る。
実バイナリの起動、hookの配送、app-serverクライアント別の操作、全規範の通読は未点検とした。

### 2026年11月22日: Claude Code 2.1.323から2.1.326

[Claude Code公式変更履歴](https://github.com/anthropics/claude-code/blob/main/CHANGELOG.md)の2.1.325と2.1.326を、`e253bcfcdb45310e229553e59f5650876768b62f` の関連規範と照合した。
2.1.324には独立した節がなく、そのバージョン固有の変更は未確認とした。

| 観点 | 照合した本文と判定 |
| --- | --- |
| 権限とsandbox | 読み取り専用Git操作やsandbox内Bashの既定が変わっても、`concepts-auto-mode.md` が記録する許可・拒否の境界は変わらない。許可済みとみなす操作の追加は不要。 |
| 複数のPreToolUse hook | `agent-basics:agent-document-standards/references/claude-hooks.md` は入力変更と拒否を分けている。提案: 2.1.326以降だけを対象に、あるhookが更新した入力を次のhookで検証する時の実機確認を追加する。出力を並行に置き換えるPostToolUseの規約とは混ぜない。 |
| Hook失敗時の診断 | 2.1.326の表示改善はhookが完了した証拠ではない。`agent-basics:agent-document-standards/references/claude-hooks.md`「出力フィールドの使い分け」の拒否・警告の区分を変える必要はない。 |
| スキルとプラグインの読み込み | 未導入・未公開と、Code Modeのインラインコマンドが許可待ちになる場合を区別する。`host-claude-code.md`「資料の取得」の実在するrootからの解決は保つ。起動済み委譲先での新規スキルの有効化は未試行。 |
| Code Mode・MCPの入出力 | 2.1.326で正確なツール名の探索や並行結果の対応に修正が入った。`host-claude-code.md`「Code Modeでのツールの探索と実行結果の回収」が求める公開スキーマ、元の呼び出しと結果の照合は引き続き必要。 |
| 委譲先の出力と再開 | 2.1.325の出力量・上限到達後の応答の修正を、`agent-toolkit:host-claude-code/references/delegation.md`「結果の受け取り方」と比較した。通知だけでは作業完了を示さない。圧縮後の復元は `work-contract.md` の既存手順を保つ。 |
| WorktreeCreate | `agent-toolkit:process-wi/references/process-wi-lane-resources.md` はhookが返した作業ツリーのパスを所有登録へ保存する。2.1.325での起動契機・実パスの修正はこの契約を変えない。 |
| HTTP hook | `agent-basics:agent-document-standards/references/claude-hooks.md`「hookスクリプトの基本プロトコル」は通信・実行失敗の `onFailure` と判定結果の拒否を区別する。履歴の設定修正から組織設定の実効値までは判断しない。 |
| Stop hookと目標 | 2.1.326でStop hook実行中の目標変更が失われる不具合が修正された。提案: 目標を変更した時は、ターンの終了通知でなく、再開後に保持された目標を確認する。 |
| 管理設定のPreToolUse拒否 | 拒否をテレメトリーへ記録する修正は、`agent-basics:agent-document-standards/references/claude-hooks.md`「出力フィールドの使い分け」の拒否を送る条件を変えない。観測時は管理設定側の拒否も区別する。 |
| 2.1.325の相対パス・複合コマンドの許可 | `host-claude-code.md`「Code Modeでのツールの探索と実行結果の回収」は入力が拒否された後に迂回しない。複合コマンドの判定修正後も、構成要素を許可済みと扱う案は採らない。相対パス・MCPとの組み合わせの実機結果は未確認。 |
| 2.1.326のLinuxでの終了処理 | sandbox内のコマンドを止めた後の空のlockファイルの修正は、`agent-toolkit:delegate/references/subagent.md`「作業ツリーと認証情報の扱い」の終了確認を不要にしない。呼び出し元で所有するプロセスと結果を確認する。 |

点検範囲は変更履歴と上記の規範に限る。
無人・予約実行のスキル起動、管理設定によるauto mode、WorktreeCreateの実パス、並行MCP結果の配送、委譲先の出力サイズと上限後の再回答は、実環境では未確認。
提案の採否と規範本文の改訂は行っていない。
