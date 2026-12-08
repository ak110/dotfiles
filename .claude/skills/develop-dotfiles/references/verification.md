# dotfilesの検証方式と計測例

| プロジェクト差分 | dotfilesの値 |
| --- | --- |
| 検証コマンド | develop-dotfiles「検証コマンドの実行」の変更パスと直接の利用側を指定したpyfltr |
| 統合の検証 | `atk lane integrate`が変更ファイルのlintと、変更したモジュールを使う試験（補助モジュールを1段たどる）を実行する（develop-dotfiles「統合の最終検証」） |
| CIの所要時間 | develop-dotfiles「テストとCIの所要基準」の10分の改善判断値 |
| リリース方式 | 通常のdevelopへのpushと全体CI、`release-dotfiles`によるCI成功済みPRのmasterへのマージ |

## pytest分割の計測例

```bash
python3 scripts/update_test_durations.py pytest-toolkit-junit-*/*.xml browser-e2e-junit-*/*.xml \
  --output agent-toolkit/agent_toolkit/_testing/test_durations.json
```
