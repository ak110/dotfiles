<!-- dotfilesリポジトリの.chezmoi-source/dot_codex/AGENTS.mdから~/.codex/AGENTS.mdへ配布する自動生成ファイル。dotfilesリポジトリのscripts/sync_generated_files.pyで再生成し、手動編集しない。本文は全リポジトリへ適用する個人用の規範である。 -->

<atk-auto source="dotfiles" kind="rules" path=".chezmoi-source/dot_claude/rules/myprojects-common.md">
# myprojects-common.md: ホスト共通の個人プロジェクト規範

同一作者の個人プロジェクトで、横断の同期・依存更新・リリースの判断を漏らさず、ユーザーが各環境で同じ使い方を続けられるようにする。
ホストを問わず、同一作者の個人プロジェクトの選定・起草・公開で下の該当する節を使う。
対象プロジェクトの一覧とホスト別の同期方針はClaude Codeの `myprojects.md` にある。

## AWI処理の開始時の横断同期

AWI処理の選定を担当するメインは、個人プロジェクトの選定前に `operate-ak110-projects` で横断同期を調べ、依存更新の要否を決める。
追加分も後続に渡す。
同じ会話で対象HEADとロックファイルが変わらなければ再利用する。
依存更新だけを担当するレーンはこの契機で起動し直さず、受領した判定を使う。

## WI作成時の追従判定

開発・検証環境、セットアップ、リリースなど、個人プロジェクトの性質や手順を変えるWIでは、反映先を確定する前に `operate-ak110-projects` の「判定手順」でdotfiles側の規範への追従も決める。

## 個人プロジェクトのリリース開始手順

`operate-ak110-projects` の「リリース運用」で、次を判断する。

- 協調モードで変更をどこまで公開するか。
- patch・minor・majorのリリース依頼でどの公開コマンドを使うか。
- 一連の作業（`process-wi`の公開工程を含む）のpushとCI成功後にリリースが必要か。

この手順は個人プロジェクトが対象で、agent-toolkit自身のversion bump、Dockerイメージの再構築、workflowの内部処理は除く。

## 公開後の案内を受け取る利用環境

使い方が変わる時は、私用のstheno（Windows）とeuryale（Linux）、仕事のWindowsとLinuxの各環境で、実施済み・要操作・不要のどれかを示す。
接続できる私用ホストでも操作はそのホストの認可内に限る。

## pytilpackに無い汎用処理の改善要望

この節は、作業対象が個人プロジェクトかどうかを問わず使う。
`agent-basics:coding-standards/references/pytilpack.md`「汎用処理を自作する前の確認」で不足が分かったら、その場ではプロジェクト内に実装して続ける。
pytilpack宛てのAWIをユーザーへの確認なしに `agent-toolkit:draft-wi/SKILL.md` の手順で投入し、完了報告で伝える。
実装とcommitが公開されるため、AWIは汎用の機能・入出力・利用場面だけを記し、元プロジェクト固有の名称・コード・データを含めない。
キューを使えない環境では完了報告で伝える。
</atk-auto>
