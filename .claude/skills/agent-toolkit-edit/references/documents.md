# 配布文書の改訂と追随

守る結果: 変更する契約に合わせて案内と生成物をそろえ、配布先環境だけで完結して判断・利用できる状態を保つ。

## 付帯作業の扱い

配布する文書もユーザーが使う成果物である。
改訂そのものが目的なら主作業とし、機能の完成に必要な追従は機能とまとめて検証・公開する。
独立して検収・公開できる変更は、見つけた時期によらず実装単位を分ける。
独立した要求を同じWIへ入れるかは`agent-toolkit:draft-wi/SKILL.md`「AWIの粒度と統合」で決める。
別件にするなら関連を示す。

## スキルとサブエージェントの編集

- `実行レビュー`の契約を変えるときは、`agent-toolkit:atk-mode`の作業`process-wi`の側と、`agent-toolkit:implement/SKILL.md`でメインが委譲元になる側の両方を同じ変更で直す（両系統は別々に実装されている）。
- process-wiのモード固有の資料は、共通の契約を参照して読み替えを定義する。
  循環依存を防ぐため共通の側の工程はモード固有の資料に依存させず、起動時に引数に合う資料を選ぶ。

## 同期先ドキュメント

- engineを足すときは、委譲先と対話のホストのそれぞれへの導入の要否を判断し、導入を見送った理由を設計の記録に残す。
- `docs/development/`に書くのは、ユーザーの決定、複数のモジュールにまたがる判断の理由と採らなかった案（1件2〜3文）、外部の仕様を確かめた記録、人かエージェントが実際に行う手順だけにする。
  1つのモジュールに収まる理由は、そのdocstringに1〜2文で書き、末尾に`pyfltr: allow-comment(判断の理由)`を付ける。
  `__doc__`を`--help`に使うファイルでは、印が画面に出るため付けない（付けなくてもチェックを通る）。
  今の動作の説明は書かない。
- WIの登録から公開までの段と担当は`docs/development/design-process-loop.md`「要求の登録から公開・振り返りまで」にある。
- ユーザーの操作が変わるときは、利用ガイドの次の節も同じ変更でそろえる。
  - 頼み方の種類と選び方: `docs/guide/requests.md`「頼み方を選ぶ」。
  - WIの登録と登録後の変更: `docs/guide/requests.md`「AWIを登録する」。
  - UWIの回答: `docs/guide/requests.md`「UWIに答える」。
  - process-loopの起動・常駐・指示・停止: `docs/guide/process-loop.md`「始める」「常駐させる」「指示を伝える」「止める」。
  - 確認のコマンド、期待する結果、復旧の手順: `docs/guide/index.md`の表から選んだ機能のページの該当する節と「困った時」。
- `.chezmoi-source/dot_codex/AGENTS.md`は`.chezmoi-source/dot_claude/rules/myprojects-common.md`から生成する。
  Codexのメインへは最初に読むスキル`agent-toolkit:atk-mode`をSessionStartのhook案内で届ける。
  `uv run --frozen python scripts/sync_generated_files.py`で同期し、計画では生成物として扱う。
- 最初に読むスキル`agent-toolkit/skills/atk-mode/SKILL.md`と`agent-toolkit/skills/delegate/references/subagent.md`の編集は生成物を変えないが、リリース時の採番の対象となる。
  各起動の区分へ届く文書は`.claude/skills/agent-toolkit-edit/references/agent-documents.md`「配送範囲表」で確かめる。
  `agent-toolkit/skills/delegate/references/subagent.md`は、`agents_server`が全modeの委譲先の起動の本文へ組み立てる元のファイルであり、`Agent`ツールの委譲先はSubagentStartの通知の案内で読む。
- 読込表は各文書の本文の表に置く。
  読込表の別ファイル化の再発は`agent_basics_standalone_invariant_test.py`が検出する。

## agent-basicsとの責務境界

成果物の品質基準は`agent-basics/skills/`へ置き、toolkitの側からは品質のスキルと自身の運用の契約を参照する。
常駐のhook、MCP、ホームディレクトリ向けの運用の規範は、toolkitの側に置く。
basicsの元のマニフェストは`agent-basics/.claude-plugin/plugin.json`で、marketplaceに載せる内容は、`.claude-plugin/marketplace.json`のagent-basicsのエントリを編集する。
`version`と`description`の同期は`.claude/skills/agent-toolkit-edit/references/distribution.md`「生成物の同期」に従う。
未対応フィールドによる導入失敗を防ぐため、toolkitのClaudeの依存配列は`.claude-plugin/plugin.json`だけに保ち、Agent Pluginsのルートマニフェストへは複製しない。

`agent-basics/`の文書を編集したときは、toolkit未導入環境で手順や参照が成り立たなくなるのを防ぐため、agent-basics単独の読者でも完結して使えることを確かめる。

1. 本文の用語、手順、参照先が、agent-basicsの中で定義されているか一般の語かを1つずつ確かめる。
2. agent-toolkitの工程名、WI系の語、`atk`の操作、役割文書や`atk-mode`の手順書の名前などを前提なしに使っていれば、一般の語へ置き換えるか、プロジェクトがその運用を定める場合に従う条件付きの記述にする。
3. agent-toolkitの判断に今も使う内容は、agent-toolkitの側の同名のスキルの参照資料へ移す。

参照先の実在とagent-toolkitの名前空間・コマンドへの依存は`agent_basics_standalone_invariant_test.py`が検出するが、新しく持ち込んだ未定義の用語はこの確認で捉える。

`agent-basics/skills/bugfix/`の`SKILL.md`か`references/`の確認観点を変えるときは、保護の退行を防ぐため、対象観点と`SKILL.md`だけを渡した独立コンテキストへ過去の失敗例を当てて同じ誤りへ進まないことを確かめる。
文章を足す変更では、`agent-basics:bugfix/references/prevention-and-ci.md`「案を比べる」に従い、肥大化を防ぐため同じ変更で消すか統合する文章を示す。

## エージェント向け文書の技術的条文

観測に基づく技術的条文の新設と改訂は、`agent-basics:evidence-standards/SKILL.md`「性能測定・仮説検証・経験保存・技術条文・コード不一致」に従い、このリポジトリでは次のとおり記録する。

1. 観測の記録は`docs/development/audit-records.md`の索引から選ぶ記録ファイルへ置き、見出しを`<ファイルパス>：<節名>：<日付>`とする。
   監査記録の冗長化を防ぐため、記録には観測日・観測時バージョン・再検証手段の3項目（根拠が試行の結果なら、結論とWIの名前も）だけを書き、条文の言い換えは書かない。
   記録ファイルは、まず`git grep -n '<ファイルパス>' -- 'docs/development/audit-records*.md'`で同じ条文の既存記録を探し、なければ索引の主題から選ぶ。
2. 環境更新ごとの本文陳腐化を防ぐため、条文の本文には観測環境とモデルのバージョンを書かず監査記録側へ置く（対象製品のバージョンは本文に書いてよい）。
3. 記録の所在の示し方は、文書の配布の範囲で分ける。
   - `agent-basics`の配布物（`agent-basics/skills/`配下）は条文に記録の所在の文を置かない。
     `agent-basics`だけを導入したエンドユーザーにも届き、`docs/development/`を指しても参照先へ届かないためである。
     プロジェクト規範（`AGENTS.md`など）と同じく、記録の見出しのファイルパスと節名が索引になる。
     テストは、見出しのファイルと節名が実在することを確かめる。
   - `agent-toolkit/skills/`（役割文書を含む）も、記録の見出しから引ける形にし、条文に記録の所在の文を置かない。
   - 配布しない文書（`.claude/skills/`）とコードは、条文の末尾に記録の所在を示す文を1文置く。
4. 条文を改める・削る前は、`git grep -n '<ファイルパス>' -- 'docs/development/audit-records*.md'`で根拠の記録を探す。
5. 条文の節名を変えた時と、条文を移したときは、記録の見出しのファイルパスと節名も同じ変更で直す。
