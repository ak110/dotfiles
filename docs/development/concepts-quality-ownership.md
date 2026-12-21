# 方針・意向: 品質基準の独立提供

## 品質基準の独立提供

コード・設計・テスト・レビュー・文章・原因分析・検証の品質基準はagent-basicsを定義元とする。
WI・委譲・承認・記録・工程管理はagent-toolkitが担い、toolkitからbasicsへ依存する。
単独導入ではtoolkitの運用機構を必要としない。
既存の技術別読込表、必要資料、標準ツール、単体HTMLのCDN採否判断と依存管理の判断を保つ（2026年10月21日のユーザー回答）。

規範をどちらのプラグインに置くかは、次の基準で決める（2026年10月28日のユーザー回答）。

- agent-basics: 成果物（報告・回答を含む）と判断の品質基準を置く。
  品質原則（quality-principles）、作る（文章はwriting-standards、コードや設計などは主題ごとの基準のスキル）、確かめる（check-execution）、評価する（review-standards）、原因を分析する（bugfix）を扱う。
  ユーザー入力を判断材料としてどう評価するかも含む
- agent-toolkit: ユーザーとのやり取りの作法（確認の要否・時機・出し方、応答の順序や態度）と、作業の進め方（WI、委譲、認可、公開、振り返り、ツール運用）を置く
- 迷ったときは「ユーザーや工程がなくても、成果物や判断の良し悪しを決める規定か」を問い、決めるならagent-basicsに置く

個々の規範をこの基準でどのスキルへ置くかは、エージェントが`.claude/skills/edit-dotfiles-norms/references/norm-layer-map.md`で決める。

ローカル端末の対応形態は、agent-basics単体とdotfiles全体の2つとする（2026年12月5日のユーザーの決定、案1）。
dotfilesを入れずにagent-toolkitだけを導入する経路は撤去し、Claude Codeクラウドの`install-claude-cloud.sh`、claude.aiとCowork向けの案内、公開マーケットプレイスへの掲載は保つ。
no-ai-wordsによるAI調の語の検出は、2026年9月25日にユーザーが「やっぱり有効にしよう」と求め、候補を全件自然な文へ書き換える案を選んだもので、維持する。
