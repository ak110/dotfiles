# agent-toolkit

コーディングエージェントへ作業を依頼し、調査・計画・実装・レビュー・公開まで一貫して進めるツールキットである。
スキル、行動規範、フック、委譲用の`agents_server` MCP、作業要求を管理する`atk` CLIを提供する。
後で自動処理する作業要求をAWI、ユーザーの回答・判断・操作待ちと結果報告をUWIと呼び、両方をまとめてWIと呼ぶ。
WIは、ユーザーの手元のキュー（private-notesリポジトリ）で管理する。

品質判断には[agent-basics](https://github.com/ak110/dotfiles/blob/master/agent-basics/README.md)を使い、次のように分担する。

- agent-toolkit: 認可・WI・委譲・セッション管理・完了報告
- agent-basics: コード・設計・テスト・レビュー・文章の品質基準

agent-toolkitはローカルではdotfilesと一緒に使う。
品質基準だけが必要な場合はagent-basicsを単独で利用でき、dotfilesを入れない端末でもagent-basicsの[導入スクリプト](https://github.com/ak110/dotfiles/blob/master/agent-basics/README.md)で導入できる。

## 対応ホストと機能

| ホスト | 利用できる機能と導入方法 |
| --- | --- |
| ローカルClaude Code・Claude DesktopのCode | dotfilesの導入でスキル・フック・MCP・CLIを設定する。dotfilesを入れない端末へagent-toolkitだけを導入する方法はない |
| Codex | dotfilesの導入でプラグインと共有MCP・CLIを設定する。フックはユーザーによる信頼確認が必要 |
| claude.aiのChat・Claude DesktopのChat | マーケットプレイスまたはZIPからスキルを利用する。CLI・フック・ローカルMCPは使えない |
| Claude DesktopのCowork | プラグインを追加する。フック・ローカルMCPの利用にはホストの対応、uvとネットワーク、組織の許可が必要 |
| Claude Codeクラウド | 専用セットアップと環境変数を設定する。[クラウドの手順](https://github.com/ak110/dotfiles/blob/master/docs/guide/installation.md#claude-codeのクラウドで使う)を参照 |
| Agent Plugins対応ホスト | `plugin.json`を含むパッケージルートを指定し、ホストが対応するスキル・MCPを利用する |
| Antigravity CLI | `update-dotfiles`が`agy`とプラグインを導入し、スキルとフックを設定する |
| OpenCode | `update-dotfiles`が本体と対話用のスキルを導入する。最初に`agent-toolkit-atk-mode`を使う。フックとMCPは登録しない |

ホストごとの配布方法を選んだ理由は[配布の構成](https://github.com/ak110/dotfiles/blob/master/docs/development/architecture-distribution.md)を参照。
プラグインの追加だけでdotfilesの全設定が有効になるわけではない。
ClaudeのZIP作成・アップロードと各環境の設定は[導入と更新](https://github.com/ak110/dotfiles/blob/master/docs/guide/installation.md#claudeaiとcoworkに追加する)を参照。

## 前提条件

ローカルでは[dotfilesの前提](https://github.com/ak110/dotfiles#前提条件)を満たしてdotfilesを導入する。
Claude Code・Codex・Antigravity CLI・OpenCodeを使うには、既定の`full`モードで導入する。

プラグインとPython依存パッケージの取得にはネットワーク接続が必要である。
委譲先を利用する場合は、使用するClaude・Codexのログインも済ませる。
追加料金の発生するAPI接続を使う場合は、[接続を登録する](https://github.com/ak110/dotfiles/blob/master/docs/guide/connections.md#接続を登録する)の手順でキーを登録する。

## 導入

ローカルでは、dotfilesの[インストール手順](https://github.com/ak110/dotfiles#インストール)でdotfiles全体を導入する。
`update-dotfiles`がClaude CodeとCodexの双方へ、プラグイン、共有`agents_server` MCP、`atk`コマンドを設定する。
`update-dotfiles`は、既存の`~/.codex/AGENTS.md`のうちユーザーが書いた部分を残す（個人の規範がある時は、標識で囲んだ区間に書き込む）。
`~/.local/bin`がPATHに含まれないという警告が出た場合は、そのディレクトリをPATHへ追加して新しいターミナルを開く。

環境ごとの手順は次を参照。

- Codexの起動・API接続・更新の反映: [Codexの利用ガイド](https://github.com/ak110/dotfiles/blob/master/docs/guide/codex.md)
- Antigravity CLIの初回認証とOpenCodeの接続先: [ホスト別の設定](https://github.com/ak110/dotfiles/blob/master/docs/guide/dotfiles-options.md#antigravity-cli)
- Claude Codeクラウド、claude.ai、Coworkへの導入: [導入と更新](https://github.com/ak110/dotfiles/blob/master/docs/guide/installation.md)

最初に起動するスキルは`atk-mode`である。

## 導入確認

Claude CodeとCodexでは、新しいターミナルで次を実行する。

```bash
claude plugin list
codex plugin list
atk --help
```

続けて、次の順に確認する。

1. 一覧で`agent-toolkit`と`agent-basics`が導入・有効化され、`atk`が起動することを確認する。
2. 新しい会話のスキル一覧に、`agent-toolkit:atk-mode`と`agent-toolkit:process-wi`があることを確認する。
3. 会話の入力欄で`/mcp`を実行し、`agents_server`が接続済み（`connected`）であることを確認する。
4. Codexでは会話の入力欄で`/hooks`を実行し、`Installed`が1以上のイベントを1つずつ全部開いて、agent-toolkitのフックの`Trust`がどれも`Trusted`であることを確認する。

確認できない時は、次のとおり対処する。

- PCの再起動直後などに、Claude CodeでMCPサーバーが接続時間切れ（`CONNECT_TIMEOUT`）になった場合は、`/mcp`で再接続できる。
  繰り返す場合は、`~/.claude/settings.json`の`env`へ`MCP_TIMEOUT`（ミリ秒。例: `"120000"`）を設定すると、接続を待つ上限を延ばせる。
- Codexのフックが未信頼・変更済みの場合は、[信頼の操作](https://github.com/ak110/dotfiles/blob/master/docs/guide/codex.md#フックが未信頼と出る)を済ませて新しいセッションを開始する。

## 最初の操作

まず対象リポジトリでエージェントへ目的と要求を直接伝えて作業を依頼できる。
後で処理する要求を登録する場合は、Claude Codeで次を入力する。
Codexでは`$atk-mode add-awi-by-user <依頼内容>`と入力する。

```text
/agent-toolkit:atk-mode add-awi-by-user <依頼内容>
```

登録したAWIを同じリポジトリでまとめて処理する場合は、Claude Codeで次を入力する。
Codexでは`$atk-mode process-wi single-lane`と入力する。

```text
/agent-toolkit:atk-mode process-wi single-lane
```

手元のキューを画面で確認・編集し、UWIへ回答する場合は次を実行し、表示されたURLを開く。
終了は`Ctrl+C`で行う。

```bash
atk serve
```

常駐実行、複数リポジトリ、定期実行、CLIからの登録・回答は[作業の頼み方と回答](https://github.com/ak110/dotfiles/blob/master/docs/guide/requests.md)を参照。
工程ごとのモデルは[工程別モデル](https://github.com/ak110/dotfiles/blob/master/docs/guide/usage-models.md#工程別モデル)で変更できる。

## 構成と機能

- [skills/atk-mode/](skills/atk-mode/): 作業の前に最初に起動するスキル。
  WI起草・処理、委譲、コミット、振り返り、会話の出力などの作業を扱い、部分的な変更はユーザー・プロジェクトの規範やプロンプトで指定できる
- [フックの構成](https://github.com/ak110/dotfiles/tree/master/agent-toolkit/hooks): 操作前の警告・遮断、セッション開始時と圧縮後の規範案内、日本語での応答・完了報告の確認など。
  対応範囲はホストごとに異なる
  - Claude Codeでは、接続・課金の設定と、その一時指定の変更を除いてツールの確認ダイアログを自動で許可し、許可した要求をログへ残す
- `agents_server` MCP: 調査・実装・レビューを別のエージェントへ委譲する
- `atk`: キュー、設定、委譲先、Web画面などを操作するCLI

検証や横断検索にはプロジェクトが定めるpyfltrの起動方法を使う。
起動方法の指定がなければ`uvx --from pyfltr2 pyfltr`を使う。

ホストごとのフックの対応範囲は[フックのホスト対応](https://github.com/ak110/dotfiles/blob/master/docs/development/design-hooks-hosts.md#フックのホスト対応)の対応表を参照。

Claude Codeで応答が終わって入力待ちになったときは、すべてのOSで端末ベルを鳴らす（設定はない）。

## 更新と削除

`update-dotfiles`でClaude Code・Codex・Antigravity CLIのプラグインとOpenCodeのスキルを更新する。
実行中のセッションは更新前のプラグインを使い続けるため、更新後は新しいセッションを開始する。
Codexのデーモン再起動を案内された場合は、[更新を反映する](https://github.com/ak110/dotfiles/blob/master/docs/guide/codex.md#更新を反映する)に従う。

`full`モードで次に`update-dotfiles`を実行すると、削除したプラグインやスキルも再び導入される。
agent-basicsを残してagent-toolkitだけを削除する手順は次のとおり。

- Claude CodeとCodexではプラグイン管理からagent-toolkitの登録を外す。
- Antigravity CLIでは`~/.gemini/config/plugins.json`の`entries`で、dotfilesの`include_only`から`agent-toolkit-agy`だけを外し、`agent-basics-agy`を残す。
- OpenCodeでは設定の`instructions`から`agent-toolkit.md`の指定を外し、dotfilesが配置した同名の案内ファイルを削除する。
  スキルはディレクトリ内の`.dotfiles-opencode-skill`の内容が`agent-toolkit`のものだけを削除する。

共有MCPの設定を確認し、今回の導入で追加した`agents_server`を除去する。
独自に追加した設定と作業記録は保持する。
更新の失敗の調べ方とCodexから更新する時の動きは[導入と更新](https://github.com/ak110/dotfiles/blob/master/docs/guide/installation.md#更新する)を参照。

## ライセンス

[MIT License](LICENSE)。
取り込んだ第三者素材の許諾条件と改変表示は[第三者表示](THIRD-PARTY-NOTICES.md)を参照。
更新履歴は[Git履歴](https://github.com/ak110/dotfiles/commits/master/agent-toolkit)を参照。
