# dotfilesの検証で使う値：agent-doc-tone

`agent-doc-tone`の対象、閾値、終了状態の説明。

## agent-doc-tone

- `agent-doc-tone`は`make test`とcommit時のpre-commit（stageした対象ファイル）で動き、単独では`uv run --frozen pyfltr run --commands=agent-doc-tone`で実行する。
- 対象はエージェントが実行時に読むMarkdown（`AGENTS.md`、`agent-toolkit/`配下のrules・skills・share、`.chezmoi-source/dot_claude/`、`.claude/skills/`）である。
  `agent-toolkit/`配下のコメント、docstring、表示メッセージ、プロンプト注入文は語彙だけを判定する。
- 指標と閾値は`scripts/check_agent_doc_tone.py`の定数とそのテストにある。
  `_DENIED_PATTERNS`（機械判定で誤用と立証できる語）に一致した説明文はファイル名と行番号を表示して終了コード1以上で止まる。
  `_CAUTION_PATTERNS`は警告だけで終了コード0になる。
- 密度（否定形で終わる文の率、`当該`の出現率）はMarkdownだけを判定し、超過は指標の比率・件数・目安と、該当する文の行番号と抜粋をすべて挙げる警告（終了コード0）であり、書き直すかは文脈で決める。
  引用ブロックは本文として数え、コードブロックと検出用データは除く。
