# 既存ファイルの編集の仕様と例

編集ツールの読取前提を満たし、同時編集されうる設定ファイルの上書き消失を防ぐ仕様と実装例を示す。

## 操作前の読取状態

Claude Codeの`Edit`と既存ファイルへの`Write`は、同じ会話で対象の絶対パスを`Read`した状態を要求する。
Code Modeの`file()`や`$`、Bash表示、別パスの`Read`、他担当の読取、過去の`Write`、リダイレクト・`cp`・`sed -i`・`iconv`はその状態を成立させない（REPLの`edit()`は読取状態を要求しない）。

## 書く直前の前提の確認

ユーザーも同時に編集しうる設定ファイルをシェルで書き換えるときは、確認と変換の間に起きた変更の上書きを防ぐため、変換に使う入力そのもので前提値の一致を確かめ、不一致なら書かずに非0終了を返す。
相手が編集中と分かっているファイルは保存完了を確かめてから書き、書込後に読み直して他の値の保持を確かめる（`jq`読込から`mv`までの微小区間の競合は残るため）。

```bash
f=~/.claude/settings.json
if jq '.modelSettings["claude-opus-5-5"].autoCompactWindow as $v
  | if $v == 400000 then .modelSettings["claude-opus-5-5"].autoCompactWindow = "auto"
    else error("前提の値が変わっている（今の値: \($v)）。書かずに読み直す") end' "$f" > "$f.new"; then
  mv "$f.new" "$f"
else
  rm -f "$f.new"
  false  # 後始末の成功で終了0にならないよう、失敗を返す
fi
```
