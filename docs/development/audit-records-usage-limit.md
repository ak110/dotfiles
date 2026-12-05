# 監査記録: 利用上限と再開

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-toolkit/skills/report-to-user/references/usage-limit.md：利用上限の予告・猶予通知への対応：2026年10月14日

- 観測日: 2026年10月14日（起草時の観測報告に基づく記録）
- 観測したバージョン: Claude Code 2.1.299
- 再検証手段: [Interactive mode](https://code.claude.com/docs/en/interactive-mode#wait-for-a-usage-limit-to-reset)でRemote Controlと`-p`の対象範囲を確認する。
  手元に保存したRemote Control接続のメイン記録を、下記の公開操作で照会する。
  通知冒頭、解除予定時刻と解除後の新turnの有無を対応付ける。
  起草時の報告は猶予通知後にユーザーの発話で再開した経過を持つ。
  元のsession記録はリポジトリ外の私有記録であり、同梱していない。
  自然発生する上限の実機再現は今回の文書同期の対象外とした

`<対象session ID>`を対象のClaude session IDに置き換えて、猶予通知の記録位置を取得する。
IDは対象の会話で実行するシェルの`CLAUDE_CODE_SESSION_ID`から確認できる。
そのsessionのtranscriptを保存しているOSアカウントで次のコマンドを実行する。

```sh
atk run-script session-review-evidence -- --claude-session-id '<対象session ID>' --fixed-string 'Usage limit reached; a short grace allowance remains'
```

`<record>:<line>`を返却された`record`と`line`の組に置き換えて、同じsession IDで全文を取得する。
拒否と解除後のturnの時系列は、照会オプションを付けずに同じsessionを取得して確認する。

```sh
atk run-script session-review-evidence -- --claude-session-id '<対象session ID>' --detail '<record>:<line>'
atk run-script session-review-evidence -- --claude-session-id '<対象session ID>'
```

元のtranscriptの絶対パスが分かる場合は、`--claude-session-id`の指定を`--transcript '<transcriptの絶対パス>'`へ置き換えられる。
引数の定義と記録が見つからない場合の診断は`atk run-script session-review-evidence -- --help`で確認する。
