# dotfilesの検証で使う値：agent-doc-tone

`agent-doc-tone`の対象、閾値、終了状態の説明。

## agent-doc-tone

- `agent-doc-tone`は`make test`とcommit時のpre-commit（stageした対象ファイル）で動き、単独では`uv run --frozen pyfltr run --commands=agent-doc-tone`で実行する。
- 対象はエージェントが実行時に読むMarkdown（`AGENTS.md`、`agent-toolkit/`配下のrules・skills・share、`.chezmoi-source/dot_claude/`、`.claude/skills/`）である。
  `agent-toolkit/`配下ではコードのコメント、docstring、表示メッセージ、プロンプト注入文も語彙の判定に含む。
- 指標と閾値は`scripts/check_agent_doc_tone.py`の定数と`scripts/check_agent_doc_tone_test.py`のテストを参照する。
  同スクリプトの`_DENIED_PATTERNS`に一致した説明文は、ファイル名と行番号を表示して終了コード1以上で止まる（pre-commitではcommitが中断される）。
  `_CAUTION_PATTERNS`は文脈で対象や動作が曖昧になりやすい表現で、警告だけを出して終了コード0で終わる。
- 密度の超過では、診断の1行目が超過した指標の比率、件数、目安と対処方針を示し、続く詳細が否定形で終わる文と「当該」を行番号と抜粋付きで全て挙げる。
  引用ブロックの段落は本文として数え、コードブロックと検出用データは密度の計算から除く。
  否定形終端率は文の数、`当該`の出現率は出現の回数で数える。
  密度は文書の成立を損なうと機械で判定できないため、どちらの超過も警告（終了コード0）にとどめ、書き直すかは文脈で決める。
  エラーにするのは、上の`_DENIED_PATTERNS`のように機械判定で誤用と立証できる語に限る。
