# dotfilesの検証方式と計測例

| プロジェクト差分 | dotfilesの値 |
| --- | --- |
| 検証コマンド | develop-dotfiles「検証コマンドの実行」の変更パスと直接の利用側を指定したpyfltr |
| 統合の検証 | `atk lane integrate`が変更ファイルとimportで選んだ試験のlintと、変わった試験と常時対象の試験（暫定）を実行する（選定と失敗後の再実行の条件は`.claude/skills/develop-dotfiles/references/verification-publishing.md`「統合時の検証の実装と観測」） |
| CIの所要時間 | develop-dotfiles「テストとCIの所要基準」の10分の改善判断値 |
| リリース方式 | 通常のdevelopへのpushと全体CI、`release-dotfiles`によるCI成功済みPRのmasterへのマージ |

## pytest分割の計測例

```bash
python3 scripts/update_test_durations.py pytest-toolkit-junit-*/*.xml browser-e2e-junit-*/*.xml \
  --output agent-toolkit/agent_toolkit/_testing/test_durations.json
```
