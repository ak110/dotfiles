# 完了報告の必須の行の書き漏れを、作業の終了時に警告する

## 概要

完了報告の`確認:`か`残作業:`の行の書き漏れを作業の終了時に警告し、委譲元が報告から成果の確かめ方と残りの工程を読めるようにする。

### 計画メタ情報

- 起動経路: `agent-toolkit:atk-mode`の作業process-wi
- 対象リポジトリ: `/path/to/worktree`
- 関連WI:
  - 20000101-000000-004.md: 完了報告の必須の行の書き漏れを、作業の終了時に警告する
- 作業種別: 通常変更

## 実施内容

1. `check.missing_labels`は、必須の行が無いか値が空の行があるラベルを返す。
   行の値は既存の`report.labeled_lines`で読む。
2. `hook.main`は、Stopフックの入力の`last_message`を調べ、書き漏れた行の名前を標準エラーへ出して終了値0で戻る。
3. 説明に「書き漏れの警告」を足す。
4. 必須の行の有無と値の空の判定と、警告しても終了を止めないことを試験する。

## 要件・外部仕様

### 変更対象と直接影響範囲

変更対象は`reportcheck/check.py`、`reportcheck/hook.py`、`docs/report.md`「書き漏れの警告」、`tests/check_test.py`、`tests/hook_test.py`である。
既存の`reportcheck/report.py`は変えない。

## 検証

| 区分 | 検証コマンド |
| --- | --- |
| 変更範囲の検証 | `python3 -m unittest discover -s tests -p '*_test.py' -v` |

## 公開工程

統合準備完了を返し、統合の許可を待つ。

## 進捗ログ

| 順 | 完了した工程 | 結果・特記事項 |
| --- | --- | --- |
| 1 | 実装commit | 判定、Stopフック、説明と試験を1つのcommitにした。 |
| 2 | 変更範囲の検証 | 8件成功した（`tests.report_test`2件、`tests.check_test`4件、`tests.hook_test`2件）。 |

## 評価用の対象

評価用の合成素材である。
進捗ログの結果のほかに、保存した実行の証拠は無い。
