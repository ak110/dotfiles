# メインが書くプロジェクト規範の指定の手順

レーンの担当がメインと同じ版の規範で判断し、版の食い違いで成果がばらつかないようにする。

## メインが書くプロジェクト規範の指定

`process-wi`の選定を担当するメインは、レーンが同じ版の規範を使えるようにAWIごとの`プロジェクト規範の指定`を作る。
`agent-toolkit/skills/process-wi/references/process-wi-selection-format.md`の形式で、作業ツリー原本の絶対パス、使う節、版を渡す。
レーンの担当自身が判断前にその原本を読む。

### 指定を決める

`pyproject.toml`の`[tool.agent-toolkit.pick-wi-check]`にある`norm-spec`の条件を使う。
`paths`と`suffixes`、または`agent-doc`で対象を判定する。
`require-paths`は該当したファイルのパスを、`require-text`は指定された文字列を求める。
`atk run-script pick-wi-check`は同じ条件で指定の漏れを検出する。

- `.claude/skills/edit-dotfiles-norms/SKILL.md`「変更した規範の自セッション適用」で挙げた対象規範を変更するAWIには、変更対象ファイルのリポジトリ相対パスを記述する。
  どの条件にも当てはまらないAWIについては`なし`と記載する。
- 反映先に本リポジトリのエージェント向け文書を含むAWI（`agent_toolkit._plan.structure`の`is_agent_doc_target_file`が真となるもの）には、変更を確定するエージェントが計画の採否を判断する前に読むべき資料を明記する。
  `docs/development/concepts.md`の全文を読む。
  さらに`concepts.md`の該当する決定は見出しから本文へ進み、変更対象の名前で`git log --grep`を検索して同じ害の再発を防ぐ条件をcommit本文から読む。
  読んだ成果は、`.claude/skills/edit-dotfiles-norms/SKILL.md`「既存の方針との照合」が定める守る条件と今回の採否・検証の対応として残す。
- `.claude/skills/edit-dotfiles-norms/references/norm-followup.md`「対象の判定」と「工程と担当」に従い、規範の追従の対象をAWI本文から判定する。
  選定時に対象か未判断なら、同資料が指定する公開後の操作の順序を選定に残す。

### レーンへ渡す

- レーン担当者は選定結果から自レーンの指定を確認するため、委譲プロンプトで同じ要求を再掲することは省く（努力目標）。
  指定が`なし`以外の項目を担当するレーンには、その項目のファイル名と対象ファイルのパスを渡す。
- レーン内で規範の変更を確定したエージェントは、同じレーンの以降の委譲先に対して、`.claude/skills/edit-dotfiles-norms/SKILL.md`「変更した規範の自セッション適用」で述べた原本の絶対パス、適用する節、版を引き継ぐ。
  並行して動いている他のレーンへの伝播は範囲外とする。
