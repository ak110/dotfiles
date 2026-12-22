# レビュー記録の形式と例

## 条件別判定行と根拠の例

```text
条項<N>: 達成|未達|根拠不足 — 根拠: <実行結果またはパス:行>
<WI> 完成条件<N>: 達成|未達|根拠不足 — 根拠: <実行結果またはパス:行>
<WI> 原文要求<N>「<要求単位の逐語>」: 達成|未達|根拠不足 — 根拠: <実行結果またはパス:行>
```

受理される根拠の例: `pytest -v tests/wait_test.py`が終了0、`test_wait_timeout PASSED`を確認し、`git show <HEAD>:path.py`のL42で分岐を確認。

## 条件別判定の区分

- `失効`・`割当外`・`背景`・`reject`: 判定値は`未達`とし、根拠先頭に区分名と判断記録・割当先WIの所在を明記する。
- `延期`・`公開後`・`任意の判断材料`: 判定値は`根拠不足`とし、根拠先頭に区分名と後続検収時機（または任意である事実）を明記する。
  動作確認のうち、エージェントが自分で確かめられず、`agent-toolkit:confirm-with-user/SKILL.md`「確認要否の判定」でユーザーにも頼まない項目は`任意の判断材料`とし、未解決の指摘にしない。

## 指摘管理表のファイル名

- 計画を含む場合: 計画と同じディレクトリの`<計画stem>.exec-review.tsv`
- CI記録基準の場合: `$CLAUDE_CONFIG_DIR/plans/ci-<開始HEAD短縮OID>.exec-review.tsv`
- WIのみの場合（表を使う時）: `$CLAUDE_CONFIG_DIR/plans/wi-<開始HEAD短縮OID>-<先頭WIのstem>.exec-review.tsv`
