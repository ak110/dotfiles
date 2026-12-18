---
name: refine-prompt
user-invocable: false
description: >
  スキルや役割文書を新設した時、指示と挙動の食い違いで改訂が必要と分かった時、モデルやホストを更新した時に、
  指示文を評価する。
---

# 指示文の評価

<!-- 元ネタ: https://zenn.dev/mizchi/articles/empirical-prompt-tuning -->

守る結果: 経緯を知らない独立評価や再現試行で指示文の読み違い・過剰制約を見つけ、読み手がユーザーの意図どおりに動ける文書へ整える。

多ターン試行と実セッション小課題比較の詳細は`agent-toolkit:refine-prompt/references/trials.md`および`agent-toolkit:refine-prompt/references/refine-prompt-trials.md`にある。

## 評価する場合

- 利用頻度の高いスキル・役割文書（`<役割名>.subagent.md`）・`atk-mode`節の新設時、および`agent-basics:bugfix/SKILL.md`で原因が指示文改訂と確定した時にシナリオ評価する。
  費用に見合わない単発プロンプトや主観的好み反映、文体・言い回しだけの変更への高額試行は省く。
- ユーザー是正によるスキル・役割文書の行動修正時は文面変更でも「実セッション由来の小課題による比較」を行い、構造変更時は「多ターン試行」、大幅削減時は任意の3条件比較、モデル・ホスト更新時は「文書の点検」を使う。

## 使用条件

Plan modeの外で実行し、委譲手段が使えない環境では「プロンプト評価担当を起動できないため直接評価」と未実施試行を明記して下書き評価し、独立評価・試行・反映はClaude CodeかCodexで完結させる。

## 進め方の選択

- シナリオ単発評価: 「ワークフロー」「プロンプト評価担当の起動と受領」「指摘の集約と改善案作成」
- 構造変更の実操作試行・是正再現試行・3条件削減比較: `agent-toolkit:refine-prompt/references/trials.md`
- モデル・ホスト更新時の点検: 「文書の点検」

## ワークフロー

1. `agent-basics:writing-standards/SKILL.md`を適用し、元依頼の一工程として進める（問題起点では`bugfix`の原因と対策範囲を入力とする）。
2. 通常は初回と同一シナリオを保つ読取専用の単発評価を選び（シナリオなし通読は実行レビューと重複するため「文書の点検」に限定）、必要に応じ多ターン試行と評価人数を決める。

## プロンプト評価担当の起動と受領

```text
起動対象: refine-prompt.subagent.md
```

<!-- input-contract:refine-prompt:start -->
<!-- 生成元: skills/delegate/roles/refine-prompt.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。

- 必須入力名: `対象プロンプト`、`シナリオ`
- 任意入力名: `点検資料`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。
  - コンテキストの重複消費を防ぐため再依頼は変更差分だけを`prompt`で送り、初回の入力は再掲しない。

<!-- input-contract:refine-prompt:end -->

### 起動

先入観による誘導を防ぐため、改訂経緯・前回指摘・期待指摘・作成モデル名・他担当の存在や版を示す語（`old`・`new`・`v2`・`fixed`等）を名前とパスから伏せる。
UTF-8保存した`対象プロンプト`・`シナリオ`（点検時は`なし`と`点検資料`）だけを`agents_server`の`start`（`subagent_md_path: "refine-prompt"`）へ渡して新規担当を並行起動する。

### 受領

引数なし`atk agents wait`で受領し、返却契約不一致時は同入力で新規担当を1回だけ再起動する。

<!-- return-contract:refine-prompt:start -->
<!-- 生成元: skills/delegate/roles/refine-prompt.subagent.md「出力」。手動編集しない。 -->
### 評価担当の返却契約

次の固定形式のみを返し、指摘ごとに`### 指摘`から`種別`の行までを繰り返す。

```text
状態: completed
### 指摘 N: <問題箇所を1行で>
- 重要度: 高 / 中 / 低
- 該当箇所: <対象プロンプト中の引用または位置を1〜2文で>
- 問題内容: <何が問題か1〜2文>
- 想定される悪影響: <この問題による行動への影響を1文で>
- 種別: 不明瞭 / 冗長 / 不足 / 誤り / 過剰な指定 / その他
```

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
`点検資料`がある場合は各指摘へ次の4行を加え、末尾に点検済み・未点検範囲と未試行の比較を記す（指摘0件でも状態と点検範囲・比較実施状況を返す）。

```text
- 対象ファイル: <対象のパス>
- 観点: <点検観点>
- 根拠: <一次資料や現物の所在、該当文言、守る価値。仮説は区別する>
- 推奨する処置: <具体的な修正案と、承認範囲・権限が広がるかの説明>
```
<!-- return-contract:refine-prompt:end -->

## 指摘の集約と改善案作成

重複指摘を集約し、`agent-basics:review-standards/SKILL.md`と`agent-basics:agent-document-standards/SKILL.md`「定義の所有者」（転記要求の排除）で採否を決めてdiff改善案を作る。
必要時のみ`agent-toolkit:confirm-with-user/SKILL.md`で確認し、反映・検証後に元依頼の残工程と完了報告へ進む。

## 文書の点検

1. 起動時配送本文・両プラグインのスキルとreferences・hook通知（ホスト更新時は該当変更関係分のみ）を列挙し、`agent-basics:agent-hook-design/references/claude-hooks.md`「モデル別の公式プロンプトガイド」から一次資料を点検資料へまとめる。
2. 1段階目の観点検索で`該当なし`・`提案あり`・`本文を読まないと判定できない`に分け、2段階目で起動時本文と未判定文書だけを評価担当（`シナリオ: なし`）へ渡す。
3. 提案一覧・全ファイル判定・未点検範囲・未試行比較をmanaged-tempへ保存して報告し、点検自体は読取専用で終えて採用編集は別AWIとし、点検記録を更新する。

## 多ターン試行

構造変更の実操作比較と3条件削減比較は`agent-toolkit:refine-prompt/references/trials.md`「多ターン試行」に従う。

### 実セッション由来の小課題による比較

ユーザー是正でスキル・役割文書の判断誤りを直す際の原例・変種各3回再現比較は`agent-toolkit:refine-prompt/references/trials.md`「実セッション由来の小課題による比較」に従う。

返す報告に含める項目: 評価対象・手法・人数、採用・不採用指摘と理由、反映差分、未実施試行（点検時は提案一覧と保存先・未点検範囲）。
