# 多ターン試行の実行手順

`multi-turn-trials`を用いて指示文改訂前後の対話・実装挙動を再現評価するコマンド例を示す。

## 素材準備と対話実行

```text
atk run-script multi-turn-trials -- prepare --case attachment-paths --output <公開素材の新規絶対パス>
```

```text
atk run-script multi-turn-trials -- run --engine claude --workspace <公開素材の絶対パス> --message-file <発話ファイル> --record <記録JSONL>
```

- ユーザー役と被験エージェント役の間では開示条件に含まれる情報だけを渡し、誘導や正解漏洩を避ける。

## 採点

```text
atk run-script multi-turn-trials -- grade --case attachment-paths --candidate <提出task.py絶対パス> --dialogue <対話JSON絶対パス> --subject-record <run記録絶対パス> --workspace <公開素材絶対パス> --output <結果JSON絶対パス>
```

```text
atk run-script multi-turn-trials -- grade --case verification-status --candidate <提出task.py絶対パス> --execution <実施情報JSON絶対パス> --subject-record <run記録絶対パス> --workspace <公開素材絶対パス> --output <結果JSON絶対パス>
```
