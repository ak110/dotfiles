<atk-auto source="dotfiles" kind="rules" path=".chezmoi-source/dot_agents/rules/myprojects-common.md">
# myprojects-common.md: ホスト共通の個人プロジェクト規範

守る結果: 同一作者の個人プロジェクトの間で、同期・依存更新・リリース判断をそろえ、ユーザーがどの環境でも同じ使い方を続けられる状態を保つ。

対象は`operate-ak110-projects`「前提」の表、ホスト別の方針は`~/.agents/rules/myprojects.md`にある。

## AWI処理の開始時のプロジェクト間の同期

オーケストレーターは、個人プロジェクトの選定前に`operate-ak110-projects`でプロジェクト間の同期と依存更新の要否を決めて後続へ渡す。
同じ会話では、対象のロックファイルが変わるまで判定を使い回す。
余った利用枠で個人プロジェクトの6観点点検を頼む前に、`operate-ak110-projects`「余り枠の潜在バグ点検の対象振り分け」で製品ごとの範囲を確かめる。

## WI作成時の波及判定

開発・検証環境、セットアップ、リリースなど個人プロジェクトの性質や手順を変えるWIでは、反映先確定前に`operate-ak110-projects`「判定手順」でdotfiles側の追従要否も決める。

## 取り込み前のWindowsの試験

CIにWindowsの試験がある個人プロジェクト（dotfiles以外では、pyfltr・pytilpack・smpr・gv・lc）では、Windowsで結果が変わりうる変更（パスの扱い、プロセスとパイプ、画面の表示など）を次のとおり扱う。
その場で`master`へ取り込む時は、取り込む担当が、その前に確認用の一時ブランチをプッシュしてCIの合格を確かめる。
gvでは`ci/gv-<WI番号>`などを使い、`verify/`で始まる名前は公開済みの配布版を試す時だけに使う。
このプッシュはレーン担当も行ってよく、確かめ終えたら、確認のために作ったブランチだけを消す。
`atk lane submit`がブランチで渡す形になる時は、コマンドがCIの合格を確かめるので要らない。

## 個人プロジェクトのリリース開始手順

`operate-ak110-projects`「リリース運用」で、協調モードの公開範囲、patch・minor・major依頼時の公開コマンド、プッシュとCI成功後のリリース要否を判断する。
本番環境への反映と運用（確認と失敗時の復旧を含む）も、作者の個人のリポジトリ（表にない`aws-www`なども含む）では全部エージェントが担当する。
agent-toolkit自身の採番、Dockerイメージ再構築、ワークフロー内部処理は各専用手順で扱う。

## 個人の規範とスキルの置き場所

個人や環境に固有の規範は`~/.agents/rules/`の下の`*.md`（サブディレクトリに分けてよい）に、スキルは`~/.agents/skills/<名前>/`に書く（WindowsもLinuxもホームの下）。
`update-dotfiles`が、Claude Code・Codex・Antigravity CLI・OpenCodeの全部へ届くようにつなぐ。
dotfilesか`~/dotfiles/plugins/`が配るファイルは、次の更新で上書きされるため配布元を直す。
ほかの人や環境でも成り立つ汎用の内容は、agent-toolkitかagent-basicsに入れる。

## 公開後の案内を受け取る利用環境

普段と違う操作や、直す前に生じたものの片付けが要る変更では、私用のstheno（Windows）・euryale・circe（Linux）と仕事のWindows・Linuxのうち該当する環境について実施済みか要操作かを示す（どの環境でも追加操作が要らない時は書かない）。
接続可能な私用ホストでも操作はそのホストの既存認可内に限定し、認可外の操作は案内へ回す。

## pytilpackに無い汎用処理の改善要望

作業対象を問わず、`agent-basics:coding-standards/references/pytilpack.md`「汎用処理を自作する前の確認」で不足が判明したら、その場は対象プロジェクト内に実装して作業を続ける。
ユーザー確認なしに`agent-toolkit:draft-wi/SKILL.md`でpytilpack宛てAWIを投入して完了報告で伝える（キュー不在環境では完了報告への記載のみとする）。
公開リポジトリなので、AWIには汎用の機能・入出力・利用場面だけを書き、元プロジェクト固有の名称・コード・データは含めない。
</atk-auto>
