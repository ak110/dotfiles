# 品質基準と作業運用のプラグイン分離

agent-basicsはコード・設計・テスト・レビュー・文章の品質基準を提供し、agent-toolkitはWI・委譲・承認・記録・工程管理を提供する。
品質基準の単独導入を可能にし、個人の作業運用を導入する範囲をエンドユーザーが選べることを目的とする。

## 定義元と読込

品質基準の正式な起動スキルは`agent-basics:writing-standards`と`agent-basics:review-standards`である。
原因分析と検証の品質は同プラグインの`bugfix`と`check-execution`が持つ。
品質判断ではbasicsのスキルを直接起動する。
toolkitの入口`agent-toolkit:atk-mode`と手順書が、運用を開始する時点で必要な運用資料を読み込む。

## 対応形態

ローカル端末の対応形態はagent-basics単体とdotfiles全体の2つである（2026年12月5日のユーザー決定）。
dotfilesを入れずにagent-toolkitだけを`install-claude.sh`・`install-claude.ps1`で導入する経路は、保守する形態が増えて検証の組み合わせが膨らむため撤去した。
両スクリプトは`--basics-only`（`-BasicsOnly`）でだけ動く。
付けない起動は、agent-toolkitも更新されたと誤解されないよう、何も変更せず終了コード2で案内して止まる。
Claude Codeクラウドの`install-claude-cloud.sh`、claude.aiとCowork向けの案内、公開マーケットプレイスへの掲載は維持する。

配送範囲はtoolkitの`agent-toolkit:atk-mode/references/agent-documents.md`、セッション記録はreview-session、内部フラグとhookの実装仕様は開発専用のagent-toolkit-editが所有する。
混在する文書では、品質を判断する条件と、委譲・表の保存・工程遷移を分ける。
basics単独のエンドユーザーには、プロジェクトが採用する認可と作業手順を適用する。
toolkit併用時には、toolkitが自身の運用契約を適用してから、各品質スキルの条件付き資料へ進む。

## 配布形式と依存方向

Claude Codeではtoolkitの`dependencies`に名前だけの`agent-basics`を指定する。
basicsのCodex配布はskillsだけなので、toolkitのhookコマンド変換用の複製を必要としない。
Agent Plugins 1.0.0向けroot manifestは共通メタデータだけを投影し、Claude固有の依存配列を含めない。

単独導入のbootstrapは、Bash版がJSONの読み取りに既存のPython 3を使い、PowerShell版がPowerShellのJSON処理を使う。

basicsは常時フックとMCPを同梱せず、ホームへtoolkit運用規範を配送しない。
toolkitの入口と手順書、役割文書とセッション操作は、toolkitを選んだエンドユーザーへの配布として保持する。

言語横断の標準ツール、単体HTMLのCDN採否判断、依存管理、技術別読込表と必要資料の読了条件を保つ。
移設のための提供元名・パス・運用呼び出しの書き換えと、既存品質本文の移動を分けて検収する。
後続プロジェクトはagent-basicsへの明示依存と品質skill名を追従させ、個人のtoolkit運用設定をプロジェクト規範へ混入させない。

## 選択理由

同じリポジトリと生成器を使うため、別リポジトリと独自の依存解決器は導入しない。
品質の定義と起動をbasicsへ集約し、工程運用をtoolkitへ分けることで、品質判断ごとの重複起動を解消する。
GitLab CIとpytilpackの技術資料、検索と秘匿値ファイルの作法もbasics単独で利用できる。
旧スキル名の転送は設けず、公開CLIの`writing-check-dash`はtoolkit内の実装へ接続する。
ホスト別の依存機能は各manifestへ投影し、ホストが提供していない自動依存を仮定しない。

## 指示の直接化と判断理由の配置

実行指針は`agent-basics/skills/agent-document-standards/references/agent-documents-basics.md`「条件と範囲の記述」「語調と現行規則の表現」が所有する。
`agent-basics:writing-standards/references/writing.md`のエージェント向け文書の項は、この実行指針を参照する。
主体・対象・動作を先に示し、選択や例外の判定に使う理由は指示の近くに残す。
長い裏付けと構成の採用理由を開発資料へ分け、単独導入に必要な説明はbasics内に保つ。

採用判断は[原論文v1](https://arxiv.org/html/2611.04367v1)を調査した登録時の記録に基づく。
単一規則・各文体1文という実験範囲を踏まえ、直接の指示を優先する執筆判断として採る。
日本語や全モデルでの遵守率改善は保証しない。
既存の文体模倣の観測とは区別する。

条件や理由の一律削除は、適用範囲や認可境界を変えるため採らない。
文体を機械的に拒否するhook、禁止語リスト、モデル別の規範の複製も、正当な条件・禁止まで拒む費用と保守箇所を増やすため採らない。
意味保持は主体・対象・行動・条件・例外・拘束力と、判断材料への到達性で検収する。

## 読込量削減とAI調の語の検出

規範の読み込み量の削減（場面別スキルへの分割、主題別分割）は、常駐量削減のユーザー要求と選択回答に基づき維持する。
no-ai-wordsによるAI調の語の検出は、9月25日にユーザーが「やっぱり有効にしよう」と要求し、候補を全件自然な文へ書き換える案を選んだもので、維持する。
変更行フィルターの新設は保守・検証を増やすため採らず、既存の基準との比較・保存済み判断と文脈レビューを使う。
必要な資料は原本から条件を選んで全文を読む。
機械の案内を本文の代わりにしない。
終了コード0の警告を文脈で判定し、必要な専門語は保つ。
対象の内容が同じなら保存済みの判断を再利用する。
