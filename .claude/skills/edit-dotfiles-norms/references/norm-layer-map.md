# 規範の層と置き場所の地図

## 層の一覧

上の行ほど読む主体が広く、読む契機が早い。
担当ごとに起動時に届く文書は`.claude/skills/agent-toolkit-edit/references/agent-documents.md`「配送範囲表」が定める。
届くかの判定は`agent-basics:agent-document-standards/SKILL.md`「既存規範による被覆の判定」が定める。
起動時に読む対象は、その起動契約と、各スキルの本文が書く読む時機の文が定める。

| 層 | 所在 | 読む主体 | 読む契機 | 置く内容 | 置かない内容 |
| --- | --- | --- | --- | --- | --- |
| 最初に読むスキル | `agent-toolkit/skills/atk-mode/SKILL.md` | agent-toolkitを導入した環境の全メイン | 作業の前と会話の圧縮後（SessionStartの案内。OpenCodeは `instructions`） | 2つの原則（役割分担・QCD）、その注意、手順（発話への応え方、手段の選び方）、案内（用語など）。足す文が、役割分担の注意・QCDの注意・手順・案内のどれかを決めてから置く | 1つの作業の手順、形式の定義 |
| 委譲先が最初に読む文書 | `agent-toolkit/skills/delegate/references/subagent.md` | すべての委譲先 | `agents_server`の起動の本文（全mode）。`Agent`ツールの委譲先はSubagentStartの通知の案内で読む | 委譲先に共通の制約、委譲元と双方が守る受け渡し（状態行、続行不能の区分、通知）、起動の種類ごとの権限 | 役割固有の手順（役割文書へ置く） |
| 場面ごとのスキル | `agent-toolkit/skills/<スキル>/SKILL.md`（ホスト固有の操作は`host-claude-code`・`host-codex`） | 場面に当たったエージェント | 各スキルの`description`の条件が成立した時 | 1つの作業の流れ（メインの報告と点検、委譲の起動・待機・受領・復旧、コミットなど） | すべての作業に当てはまる決まり（最初に読むスキルへ置く）、形式の定義 |
| 条件付きの手順と細則 | `agent-toolkit/skills/<スキル>/references/` | スキルの本文が読む時機を示したエージェントと、起動の本文（`startup_documents`）で受け取る委譲先 | スキルの本文が書く読む時機に当たった時、役割の起動時 | 特定の役割か条件だけが使う手順、形式の定義、条件表、仕様、例、測定結果 | そのスキルを起動した担当が毎回使う行動と停止・再開の判断（`SKILL.md`へ置く） |
| 役割文書 | `agent-toolkit/skills/delegate/roles/<役割名>.parent.md`・`<役割名>.subagent.md` | 委譲元（`.parent.md`）、委譲先（`.subagent.md`） | `.subagent.md`は起動の本文として届き、`.parent.md`は委譲元が起動の前に読む | 役割固有の入力、手順、返却形式、受領と検収 | 他の役割や全エージェント共通の規定 |
| agent-basicsのスキル | `agent-basics/skills/<スキル>/SKILL.md`と`references/` | 品質基準を適用する全プロジェクトのエージェント | 常時（frontmatterの`description`）、スキル起動時（本文）、本文が書く読む時機（references） | 成果物の品質基準（文章、コード、設計、レビュー、検索、不具合対応） | agent-toolkitの工程・WI・委譲の運用、dotfiles固有の事実 |
| フック通知・CLIの出力 | `agent-toolkit/agent_toolkit/_hooks/`、`agent-toolkit/hooks/`、`atk`の`次の操作` | 通知の契機に当たったエージェント | 操作・ターンの境界（フックの発火、コマンドの実行） | 機械的な検出・強制の結果、必要な操作、規範の節への参照 | 判断手順や条件の本文（規範の節に書いて参照する） |
| dotfilesのプロジェクト規範 | `AGENTS.md`、`.claude/skills/`（本スキルなど） | 本リポジトリを編集するエージェントだけ | 常時（`AGENTS.md`）、スキル起動時、本文が書く読む時機 | 本リポジトリ固有の構成、開発・公開手順、記録の所在 | 配布先でも必要な規範（agent-basics・agent-toolkitへ置く） |
| 個人の規範とスキル | `.chezmoi-source/dot_agents/rules/`・`.chezmoi-source/dot_agents/skills/`（配布先は`~/.agents/`） | 作者のホストで動くエージェントだけ | 常時（規範）、スキル起動時 | 特定のホスト・プロジェクト・環境の名前か事情が要る内容（接続先、プロジェクトの一覧、作者の環境での認可など） | ほかの人や環境でも成り立つ決まり（agent-basics・agent-toolkitへ置く）、配布物が既に定める決まりの再掲 |

設計記録（`docs/development/design*.md`）とコミット本文は経緯と理由の記録、`docs/development/concepts*.md`は守る方針とその理由の記録であり、どちらも実行時に従う規定を置く層には含めない。
配布形式と配布先の対応は`.claude/skills/dotfiles-repo-layout/SKILL.md`、agent-basicsとagent-toolkitの境界の理由は`docs/development/design-hosts.md`「品質基準と作業運用のプラグイン分離」を参照する。
