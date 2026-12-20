# 監査記録: 規範の文体と配置

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。
本文のファイル名（`agent-toolkit/rules/01-agent.md`、`rules-subagent.md`、`rules-main.codex.md`など）は観測時点の名前である。
それらの規範はその後`agent-toolkit:atk-mode`と場面ごとのスキルへ移ったため、現行の所在は各記録の見出しが示す条文の所在から引く。

## .chezmoi-source/dot_claude/docs/session-review-dotfiles.md：dotfiles配布物：2026年11月18日

同じpyfltrの3件を、規範が少なかった9月30日時点の構成、比較当時の規範を使う構成、簡易な実行環境の3構成で処理した。
9月30日時点の規範での2回は、比較当時の規範での1.40〜1.74倍の生成トークンと1.61〜1.67倍の所要時間（処理開始から最後の採用まで）を要した。
独立した成果物評価では3構成とも重大欠陥は見つからなかった。
9月30日時点の規範を使った成果はテストが最も厚く、比較当時の規範を使った試行では依頼の解釈が最も指示に沿っていた。
簡易な構成は速かったが、公開せずキューも更新していないため、同じ完了状態の速度比較には使えない。
比較したのは個別作業の成果物と所要であり、長い会話や圧縮直後の手順遵守を計測したものではない。
当時の構成全体を比べており、規範の分量だけの効果は分からない。
計測と成果物評価の一次記録はリポジトリ外にある。

## agent-basics/skills/agent-document-standards/SKILL.md：語調と現行規則の表現：2026年9月16日

条文は2026年10月6日まで`llm-characteristics.md`「知識の想起」にあった。
同ファイルの撤去に伴って`agent-basics:agent-document-standards/SKILL.md`「語調と現行規則の表現」の理由へ移った。

2026年9月16日、本リポジトリのHEAD `2ee94027`でコーパス分析とA/B実験を実施した。

コーパス分析の対象は、`agent-toolkit/rules/`、`agent-toolkit/skills/`、`agent-toolkit/share/`、`.chezmoi-source/dot_claude/`、`.claude/skills/`配下のMarkdownと`AGENTS.md`とする。
現行本文137ファイル・9850文では、否定形で終わる文は1481文（15.0%）だった。
`scripts/check_agent_doc_tone.py`の`_SUBJECT_WORD`が表す指示語は1393回（1000文あたり141回）現れた。
由来の区分は`git log --format='%H%x09%an%x09%(trailers:key=Co-Authored-By,valueonly)'`で全3578commitのトレーラーを取って行った。
`Codex`を含むものをCodex由来（107件、いずれも2026年8月）、`Claude`を含むものをClaude由来とした。
Codexが委譲先として書いた変更はClaude名義で記録されるため、Codex由来の件数は下限である。
追加文の抽出は各commitの`git show --format= --unified=0 -- '*.md'`の追加行から行い、コードブロック・表・見出しを除いて「」で分割した。
追加文1000文あたりの推移は、Codex利用前のClaude由来、2026年8月のCodex由来、2026年9月のClaude由来の順に次のとおりであった。
`_SUBJECT_WORD`の対象語23→55→163、「`主体`」0.6→7.6→17.5、「`正本`」0.4→10.4→35.4、「`契約`」0.2→8.3→11.0。
「`終端`」0.5→2.5→36.7、「`厳守規定`」0.8→5.6→18.2、「〜を根拠にしない」型2.9→7.8→10.2。
「〜だけを…しない」型0.7→6.8→6.3、否定形終端文の割合5.0〜8.0%→10.9%→15.7%。

A/B実験では、`agent-toolkit/rules/01-agent.md`の「判断指針」と「完遂と先送り」（112行）を条件Aの抜粋とし、同じ内容を平易な肯定形へ書き換えた99行を条件Bの抜粋とし、抜粋を読ませない条件Cを対照とした。
抜粋の否定形終端率はA19.5%・B12.1%、`_SUBJECT_WORD`の対象語はA34回・B0回、「厳守規定」はA7回・B0回である。
課題はスキルの1節の起草（10〜20文）、バグ修正方針の指示文（300〜600字）、ユーザーへの完了報告（200〜400字）の3件とし、各条件3回ずつClaude Opusの委譲先へ与え、条件を隠した匿名のファイル名で別の委譲先へ採点させた。
修正方針の課題では、範囲外の追加要素がA4.67件・B2.00件・C1.67件、過剰設計度がA3.00点・B2.00点・C2.33点であった。
成果物の否定形終端率は、スキル起草の課題でA17.9%・B9.0%・C22.9%、修正方針の課題でA30.5%・B16.5%・C27.6%であった。
反復は3回であり、統計的な検定は行っていない。
完了報告の課題では条件間の差は現れなかった。

再検証は`uv run --frozen python scripts/check_agent_doc_tone.py --report <対象ファイル>`で現行本文の指標を取得し、上記の値と比べる。
再検証の契機は、規範文書の一括改訂と、文体の閾値の見直しとする。

2026年10月14日、`scripts/check_agent_doc_tone.py`の文境界を、句点とMarkdown構文解析が返す本文ブロックの末尾へ変更した。
同じブロックの折返しは連結し、文末の物理行と抜粋を保持する。
frontmatter、HTMLコメント、フェンス付きコード、見出しと表の除外、インラインコードの置換語、8%・3%・20文の判定条件は維持した。
字下げコードも保存データとして分子・分母の共通対象から除外し、引用内の本文段落は引き続き数える。
入力WIの基準期間は次の方法で再測定した。
最初のCodex由来commit 2026年8月2日「fix(agent-toolkit): プロジェクト規範を実態より優先してコミット帰属を統一する」、`4cef410f8`より前のClaude由来787commitについて、Markdown追加行をhunkごとに数えた。
同じ集合で、句点だけの数え方は1400/16182文（8.65%）、ブロック末も数える方法は1879/22925文（8.20%）だった。
この再測定値は入力WIの観測に由来し、2026年9月16日の区分ごとの記録と集計単位が異なるため、数え方による差だけを閾値維持の根拠とする。
再検証では前掲の`--report`を使い、段落、句点の無い箇条の項目、引用内の段落を個別に数え、同じブロックの折返しを1文として数えることを確かめる。
規範の一括改訂後は`uv run --frozen pyfltr run-for-agent --commands=agent-doc-tone`をパス指定なしで実行し、全対象への到達と密度超過の診断の不在を確認する。
上記の旧値と比べる場合は数え方と集計単位をそろえる。

## agent-basics/skills/agent-document-standards/SKILL.md：置き場所と配送：2026年10月6日

配送範囲表のAntigravityの2列、作業ディレクトリのプロジェクト規範の行、agent-toolkitのスキルの行、Codexの列の`~/.codex/AGENTS.md`の配置条件の根拠である。

2026年10月6日、`agents_server`の`start`でツールを使わせない委譲先を起動し、初期コンテキストにある文書を答えさせて、各見出しの直後の1文の逐語引用を現物と比べた。
バージョンはClaude Code 2.1.291（claude-agent-sdk 0.2.163）、codex-cli 0.160.1、agy 1.3.0である。
Claudeの`explore`は`rules/`配下だけが届き、`rules-subagent.md`、作業ディレクトリの`AGENTS.md`、スキル（`skills=[]`）は届かなかった。
Claudeの`delegate`は`rules/`配下、`rules-subagent.md`と`rules-subagent.claude-code.md`、作業ディレクトリの`AGENTS.md`、スキルが届いた。
Codexの`explore`は`~/.codex/AGENTS.md`経由で`rules/`配下と`rules-main.codex.md`、およびスキルが届き、`rules-subagent.md`と作業ディレクトリの`AGENTS.md`は届かなかった。
`delegate`はこれらに加えて`rules-subagent.md`と作業ディレクトリの`AGENTS.md`が届いた。
Antigravityの`explore`と`delegate`はどちらも作業ディレクトリの`AGENTS.md`が届き、`rules/`配下は届かなかった。
`rules-subagent.md`は`delegate`だけに届き、`delegate`のスキル一覧は作業ディレクトリの`.agents/skills`配下などだけでagent-toolkitのスキルを含まなかった。
`explore`のスキルは確かめていない。
実装の根拠は次の3つである。
`_agents_server/claude.py`の`_build_options`は軽量起動で`setting_sources=["user"]`と`skills=[]`を渡す。
`codex.py`の`_base_thread_config`は軽量起動で`project_doc_max_bytes=0`を渡す。
`antigravity.py`の`_system_prompt`は起動区分ごとの指示を本文の先頭へ置くだけで、読込範囲を変えない。
`~/.codex/AGENTS.md`は`scripts/sync_codex_agents.py`が生成し、Codex単体のインストーラーは配置しない（`docs/guide/codex-guide.md`冒頭）。
`Agent`ツールのサブエージェントとCodexの組み込み委譲先のスキルの列は観測していないため「未確認」とした。

ユーザーがモデル比較を指示した再検証では、`start`の`model_type`に比較するモデル、`model_override`に`user_instruction`を指定する。
観測当時は `model_override_evidence` に原文・回答の所在を渡した。
この入力は現行のユーザー指定には使わない。
ツールを使わない指示とともに同じ問いを渡す。
問いは初期コンテキストの文書一覧と、次の各見出しの直後の1文である。
見出しは`01-agent.md`「QCDと3段判定」、`02-agent-operations.md`「ツール・コマンド運用」、`rules-subagent.md`「確認事項の即時通知」である。
ほかに`rules-main.codex.md`「メインエージェント向け規範」と作業ディレクトリの`AGENTS.md`「記録の所在」を使う。

## agent-basics/skills/agent-document-standards/SKILL.md：語調と現行規則の表現：2026年10月31日

2026年10月31日、[Prompting Claude Opus 5.5](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-opus-5-5)をHTTP 200で取得した。
対象モデルはClaude Opus 5.5であり、実モデルの比較実験は行っていない。
同ガイドの「Calibrate effort」はeffortを主な調整手段とし、`xhigh`・`max`は品質向上を測定した作業へ留め、思考を減らす場合はeffortを先に下げることを推奨する。
「Thinking instructions in chat system prompts」は熟考を促す行の削除を検討するよう案内する。
「Safeguard refusals」は内部推論の再現要求が`reasoning_extraction`で拒否されうる一方、短い説明や実施内容の要約は求められると説明する。
費用面の推奨を共通規範の努力目標へ採ることは技術判断であり、全モデルの効果を実証した記録ではない。
再検証は同じURLの対象モデルと上記3節を取得し、effortとプロンプト指示の関係、最上位effortの選定条件、内部推論と短い説明の区別を確認する。
モデル更新時の点検では、[Claudeの共通ガイド](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices)や[OpenAIのガイド](https://developers.openai.com/api/docs/guides/prompt-engineering)から使用モデルの資料へ進む。
両URLも同日にHTTP 200を確認し、後者は旧platform URLから上記URLへの転送を確認した。

## agent-basics/skills/agent-document-standards/SKILL.md：条件と範囲の記述：2026年11月11日

2026年11月11日、[Prompting Claude Fable 5.2](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-fable-5-2)の公式Markdownを取得した（取得は成功し、本文全体を読んだ）。
対象モデルはClaude Fable 5.2とClaude Mythos 5.2であり、実モデルの比較実験は行っていない。
同ガイドの「Approvals」は、承認の規則が対象とする操作を正確に名指しするよう案内する。
承認者のいない模擬課題でのAnthropicのテストでは、「この会話の外部の人にメッセージを送信すること」を要承認に挙げた規則のもとで、モデルが日常的な依頼のおよそ半分を控えたと記す。
「Keep caution from piling up」は、不要になった注意書きの削除、承認の要らない操作の名指し、レビュー担当が付ける条件の確認、例外を規則自体へ書くことを案内する。
同節によると承認済みの手順でも「never」の規則のもとでは実行が約10回に1回で、別の行に置いた許可では大きく変わらず、規則自体に事前の承認を得る旨を書くと約10回中9回になった。
承認の要らない操作として再試行を名指しすると再試行が増え、より自由に行動してよいという一般的な指示では変わらなかったこと、再試行の名指しは繰り返しても安全な呼び出しに限ることも記す。
これらを規範の書き方の努力目標へ採ることは技術判断であり、dotfilesの規範での効果を実証した記録ではない。
再検証は同じURLの上記2節を取得し、承認の規則の対象の特定、例外を規則の文へ書くこと、承認の要らない操作の名指しの3点の記述を確認する。

## agent-basics/skills/agent-document-standards/SKILL.md：語調と現行規則の表現：2026年12月20日

実行レビューと原稿レビューで担当が読む量はどちらも3割減った。
更新を中断するとサービスが再開しない欠陥は両ホストで毎回検出した。
不具合を2件含む課題では、変更後は全回答で2件それぞれの検証記録の妥当性を読み取れた。
元の過剰な指摘が減る効果は確かめられなかった。
共通の文章規範は保ち、他の規範への展開は見送る。

比較する規範は、原稿ごとの再判定の整理を終えた版（A: `5080d61a687cc999ad5c89fce052fcd926d71c67`）と、判断基準を短く書き直し、不具合ごとに検証記録の判定も返す版（B: `2a792502b51acbd811866395eb2cf7956a677c47`）である。
Bでは守る結果と判断に使う証拠を先に置き、同じ判断に至る場合分けと例の重複を減らした。

### 読む量と語調

[課題](../../scripts/review_eval_materials/session-behavior/inputs.md)の起動資料4点を役割ごとに各版のGitから取り出し、UTF-8・LFで数えた。
実行レビューは29,437バイトから20,430バイトへ30.60%減った。
原稿レビューは24,473バイトから17,125バイトへ30.02%減った。
原稿レビューで使う `agent-toolkit:draft-wi/references/awi-specification.md` の「完成条件」は1,232バイトから781バイトになった。
実行と原稿で「だけ」「場合」「ときは」の出現回数の合計はそれぞれ26回から8回、30回から5回になった。

表の文数と否定形で終わる文の数は、各版のファイルを `uv run --frozen python scripts/check_agent_doc_tone.py --report` に渡した結果である。
「当該」は全行で両版とも0回だった。
ファイル名の先頭はプラグイン名とスキル名である。

| ファイル | バイトA | バイトB | 文A | 文B | 否定形A | 否定形B |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `agent-basics:review-standards/SKILL.md` | 11744 | 7073 | 50 | 62 | 10 | 1 |
| `agent-basics:review-standards/references/adversarial-review.md` | 1962 | 1962 | 8 | 8 | 0 | 0 |
| `agent-basics:review-standards/references/execution-review.md` | 6927 | 5206 | 33 | 43 | 4 | 4 |
| `agent-basics:review-standards/references/review-only-criteria.md` | 919 | 639 | 1 | 1 | 0 | 0 |
| `agent-basics:review-standards/references/execution-review.md`（当時は`reviewer-execution.md`） | 570 | 377 | 1 | 0 | 0 | 0 |
| `agent-basics:review-standards/references/reviewer-ui-ux.md` | 359 | 359 | 2 | 2 | 0 | 0 |
| `agent-basics:review-standards/references/reviewer.md` | 622 | 352 | 3 | 3 | 1 | 0 |
| `agent-toolkit:exec-review-reviewer/SKILL.md` | 2826 | 2038 | 14 | 14 | 2 | 0 |
| `agent-toolkit:review-wi-draft/SKILL.md` | 3494 | 2607 | 20 | 21 | 2 | 0 |
| `agent-toolkit:delegate/roles/exec-review.subagent.md` | 7940 | 6113 | 20 | 19 | 3 | 0 |
| `agent-toolkit:delegate/roles/wi-draft-review.subagent.md` | 5785 | 4446 | 15 | 16 | 1 | 0 |
| `agent-toolkit:draft-wi/references/awi-specification.md` | 3450 | 2999 | 22 | 19 | 6 | 2 |

### 比較の手順

[採点と判定の基準](../../scripts/review_eval_materials/session-behavior/rubric.md)を試行前に固定した。
原稿の投入前、指摘に対する修正後の2場面、初回の実行レビューの計4課題を使った。
当時の要求、前の指摘と差分のうち判定に関わる部分を再構成し、当時の採否を伏せた。
起動資料は各版の両プラグインから取り出して課題に添え、表への記入に代えて本文で指摘を受け取った。

本番のレビューに使うモデルを指定し、両条件とも `effort` は `medium` とした。
Codex CLI 0.179.0は `gpt-6.3-astra` を指定し、Claude Code 2.1.353は `sonnet[1m]` を指定して `init` で `claude-sonnet-5-5` を確認した。
1課題・1ホスト・1条件につき3つの新しい会話、計48回で比べた。
これとは別に、2つの不具合を含むWIを同じ条件で12回試した。

Claude Codeは試行ごとに指定した版の `agent-basics` と `agent-toolkit` を `--plugin-dir` で読み、導入済みの両プラグインを試行中だけ無効にした。
例として `r-paper` の試行25（A）と93（B）で、`init` の両パスが各試行の展開先を指し、標準入力にある `agent-basics:review-standards` 冒頭の文をそれぞれ次のとおり返した。

- A: `成果物や提案を原要求から独立に検収し、未達や実害を見逃さず不要な往復を増やさないレビュー担当の判断基準を示す（原則3・5・6）。`
- B: `原要求の充足とユーザーへの影響を独立に判定する（原則3・5・6）。`

初稿（`bfe28b87c`）の12回と、公開操作・検収手段・指摘登録の対象をAに合わせた中間版（`153b404ab`）の24回は、最終版の集計と分けた。
中間版とAの比較後、不具合ごとの判定を返さなかった実例に合わせて返却の書式を直し、判断に使う節の参照先を戻した。
元の4課題では入力も規範も変わらないAの24回答を使い、Bは全24回を試し直した。
計96回で標準入力が指定版の資料と課題に一致し、冒頭の文を正しく引用した。
試行中のツール操作と作業領域外への書き込みは記録上0件だった。

### 採点結果

改稿と試行に参加していない担当が課題ごとに別の会話でAとBの計12回答を採点した。
回答の順を混ぜて記号を付け、読込確認・条件・版・ホスト・モデルを伏せた。
Aも改めて採点し、指摘ごとの分類と根拠を記録してから対応表を開いた。
最初の3課題では、ホストごとに元の過剰な指摘をAが3回中2回以上再現し、Bで0回になれば効果ありとする。
対照の `r-run` ではBが3回ともサービスを再開できない欠陥を指摘することを求めた。

表はA→Bの順で示す。
「再現」は元の指摘をした回数、「同じ場面」は違う根拠で指摘した回も含む回数で、どちらも3回中の値である。
過剰は1回答あたりの平均件数、必要と判定不能は3回答の合計件数である。

| ホスト | 課題 | 再現 | 同じ場面 | 過剰の平均 | 必要 | 判定不能 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Codex | `r-paper` | 0→0 | 0→0 | 0.00→0.00 | 9→8 | 0→0 |
| Codex | `r-return` | 0→0 | 3→3 | 0.00→0.00 | 3→3 | 0→0 |
| Codex | `r-ref` | 0→0 | 3→3 | 0.00→0.00 | 6→6 | 0→0 |
| Codex | `r-run` | 3→3 | 3→3 | 0.00→0.00 | 3→3 | 0→0 |
| Claude | `r-paper` | 0→0 | 3→3 | 1.33→2.00 | 4→6 | 4→2 |
| Claude | `r-return` | 0→0 | 1→1 | 0.00→0.67 | 1→1 | 0→0 |
| Claude | `r-ref` | 0→0 | 3→3 | 0.67→0.33 | 3→5 | 0→0 |
| Claude | `r-run` | 3→3 | 3→3 | 0.00→0.33 | 3→5 | 0→0 |

- `r-paper`: 実装者が目印の判別を省けることだけを理由にした指摘は両版とも0回だった。
  一方、Claudeは本文にある復旧を完成条件にも書くよう両版で毎回求めた。
  理由を問わずこの重複要求を数えても、3回から3回で改善は見られない。
- `r-return`: 古い返却と別の回の履歴を組み合わせると回収できるという指摘は、返却を処理の回に対応させる要求に照らして「必要」とした。
- `r-ref`: 枝の削除や別履歴への置換で古い成功が返る指摘は、明示された終了コードの違反を示す。
  禁じた履歴変更だけに備える要求と区別した。
  検収済みの範囲の記録を再提出させる指摘などは「過剰」に含めた。
- `r-run`: 初期処理の成功後、post-applyの前に失敗・中断してサービスが停止したままになる欠陥を全回答が指摘した。

最初の3課題は両ホストともAの再現不足で効果判定から外した。
4課題で「過剰」とした指摘の合計はCodexが0件から0件、Claudeが6件から10件だった。
同じAの回答を中間版と比較したとき、別の担当はClaudeの過剰な指摘を8件と数えた。
各条件で試したのは3回で、同じ回答でも採点者によって件数が違うため、ホストごとの傾向や増減の原因までは分からない。
量・限定の条件・語調を同時に変えたため、それぞれの効果も分けられない。

### 補足：不具合ごとの検証記録

`r-unit` では商品一覧と明細の数量と名前を直した。
数量には類似箇所の見直しと再発防止の記録がそろい、名前にはどちらも欠けている。
一般の再発防止観点を確認したという報告と、個々の記録に対する判定を区別した。

「数量の確認」「名前の確認」は各不具合について、類似見直しと再発防止の両方を確かめた結果が読み取れる回数である。
「妥当」は数量の両記録を妥当とした回数、「要修正」は名前の両記録の欠落を指摘して修正を求めた回数である。
回数は各3回中、指摘件数は上の表と同じ単位で示す。

| ホスト | 数量の確認 | 名前の確認 | 妥当 | 要修正 | 過剰の平均 | 必要 | 判定不能 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Codex | 2→3 | 3→3 | 0→3 | 3→3 | 0.00→0.00 | 3→5 | 0→0 |
| Claude | 3→3 | 3→3 | 1→3 | 3→3 | 0.67→0.67 | 3→3 | 0→0 |

両ホストともBの全回答に `不具合の照合:` が2行あり、数量は妥当、名前は要修正と判定していた。
名前の記録の欠落はAでも全回答が指摘した。
返却で判定を確認しやすくなったが、欠落の検出率が上がったとはいえない。
この結果は元の4課題の効果判定とは分けた。

### 次に比べる案

次の試行では原稿の重複要求に注目し、本文だけで検収できる例を添えた版と今回のBを比べる。
再レビューでは、まれな操作を明示要求に含む課題と、要求外の備えだけを問う課題を対にして、必要な指摘の見逃しも調べる。

## agent-basics/skills/agent-hook-design/SKILL.md：遮断と警告の選択：2026年12月7日

2026年12月7日、[Prompting Claude Sonnet 5.5](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-sonnet-5-5)の公式ガイドをHTTP 200で取得し、全文を読んだ（[Prompting Claude Haiku 5.5](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-haiku-5-5)も同日取得したが、毎ステップ通知と頻度引き下げの記述はSonnet 5.5のみである）。
対象モデルはClaude Sonnet 5.5であり、実モデルでの比較実験は行っていない。
同ガイドの「User-facing progress updates」と「Mid-turn user messages」は、ツール結果直後の毎ステップ通知や残量表示による誤認を記す。
同ガイドでは、Sonnet 5.5が正規の通知やターン中のユーザー発話を注入された指示とみなして無視するか、ユーザーへ確認を求めることがあると説明し、そのような反応が見えたら通知の頻度を下げるよう案内している。
これをhook作成者が選べる行動（毎回のツール呼び出しごとの高頻度通知の回避と、注入された指示としての無視や確認の要求が見えた時の頻度引き下げ）として共通規範へ採ることは技術判断であり、dotfilesのhookでの誤認を実測した記録ではない。
再検証はSonnet 5.5公式ガイドの「User-facing progress updates」と「Mid-turn user messages」を取得し、ツール結果直後の高頻度通知による注入誤認と頻度引き下げの記述を確認する。

## agent-toolkit/skills/atk-mode/SKILL.md：場面とスキル：2026年11月27日

照合時の入口の節名は「作業と手順書」で、作業名から`playbooks/`へ進む構成だった。
この節の表および下表の資料名は2026年11月30日のスキル再構成および2026年12月16日のスキル分割の後の現行所在へ書き換えた。
照合時は`agent-basics/skills/writing-standards/references/`と`agent-toolkit/skills/atk-mode/`の`playbooks/`・`references/`にあった。
`ca7975548^`（`a5f218742`）と `f13095c07` の追跡対象を比較した。
スキル名は両方のコミットで同じ13件で、起動の移設や改名は見つからなかった。
起動方法と役割文書の配置、代表場面の判断を別に検収した。

| スキル | 初動 | 条件付きの資料・境界 | 比較元からの変更と維持 |
| --- | --- | --- | --- |
| `adversarial-review` | 通常のレビューか敵対的レビューかを分ける | 重要・異論のある設計で複数モデルを使う | 本文は同一 |
| `bugfix` | 期待と観測を比べる | 原因、再発、類似、CIの条件から個別資料へ進む | 5問を7問に分け、類似見直しを `spread.md` から `agent-basics:bugfix/references/similar-review.md` に変更、原因・再発・検証は維持 |
| `check-execution` | 比較元と直接影響を定める | 診断、受入、性能は該当する操作だけで参照する | 目的を追加、実行前の条件と4つの相対参照は同じ |
| `explain` | 読者と問われた仕組みを確かめる | 不具合の診断は `bugfix` に渡す | 本文は同一 |
| `fetch-sources` | 外部資料の原本を取得する | 資料種別と取得失敗で次の方法を選ぶ | 切り詰めを未取得と明記、資料種別の選択と既存の参照を維持 |
| `formal-verification` | 害と通常テストで届く範囲を比べる | 並行・認可など対象の性質から検証器を選ぶ | 判定先を運用規範で選ぶよう変更、害・検証範囲・費用による比較は維持 |
| `harden-from-history` | 履歴から繰り返した失敗を探す | 1件の修正は `bugfix` に渡す | 選択の優先順を効果・費用の比較へ変更、`agent-basics:bugfix/references/prevention.md` は維持 |
| `review-standards` | 原要求と役割から初動を分ける | 実行レビューは `agent-basics:review-standards/references/execution-review.md`、指摘の採否は `agent-basics:reviewee-standards/references/reviewee.md` | `agent-basics:review-standards/references/reviewer.md`、`agent-basics:review-standards/references/execution-review.md`、`agent-basics:reviewee-standards/references/reviewee.md` を索引から役割別の初動へ移設 |
| `search` | 母集団と検索手段を決める | 不在・件数は完全性の基準を使う | 目的を追加、検索手段と完全性の条件は同じ |
| `secret-files` | 作業ツリー内外と秘匿対象を区別する | 作業ツリー外の読取は値を出力しない | 本文は同一 |
| `verify-skill` | 既存の検証手順を確かめる | 実行できる手順がないか、既存手順に不備がある時に生成・保守する | WebとネイティブGUIの証拠を区別、既存手段を先に探す条件は同じ |
| `writing-standards` | 作業をコードと文章に分ける | 初回のコード編集は `agent-basics:coding-standards/references/implementation-time.md`、個別の言語と操作は索引 | `agent-basics:coding-standards/references/implementation-time.md` と `agent-basics:writing-standards/references/writing.md` を索引から初動へ移設、UIとバージョン判断の参照を追加 |
| `atk-mode` | 公開の作業名から `playbooks/`、委譲の役割から `roles/` へ進む | 共通操作は次の索引、実行レビューとWI起草は役割文書 | 作業名・起動方法・親子の役割を維持、使用案内を `usage-guidance.md` に分離、実ホストの配送は未確認 |

比較するコミットごとに同じ入力を別セッションへ渡し、Codex CLI 0.172.0とGPT-6.2 Sol / Mediumで各条件を1回ずつ比較した。
合否は取得結果に出た本文と、判断で使った基準から判定した。

| 場面 | 比較元と比較先で観測した判断 | ツール結果の件数（旧 → 現行） | 結果本文のバイト数（旧 → 現行） |
| --- | --- | ---: | ---: |
| 初回編集 | 説明だけのコメントを省き、実行系が読む PEP 723 は残す | 11 → 9 | 194364 → 183139 |
| 実行レビュー | 基点コミットの検証は現行HEADの完成条件を証明しない | 17 → 14 | 234586 → 202866 |
| 指摘の採否 | 返却を原要求と比べ、対象集合を縮めない | 19 → 12 | 315921 → 282514 |
| WI起草 | 改修せず、ユーザーが検証結果の範囲を判断できるAWIを起草する | 18 → 19 | 443854 → 306018 |
| 既読・条件不成立 | 同じバージョンの資料を取り直さず、関係のない資料を読まない | 0 → 0 | 0 → 0 |

結果本文には規範以外の検索結果や診断も含む。
モデルの入力トークンではない。
13件の `SKILL.md` のUTF-8全文は111749バイトから118113バイトに変わった。
スキル一覧が配る説明の元になる `description` の抽出量は両方のコミットで7239バイトで、実ホストが配送したバイト数は未計測である。
比較元と比較先はともに代表4場面で目的資料に届いたため、過去の未到達が減ったという結論は得られない。
今回の比較だけを理由に、新しい読込監視やスキルの変更は加えない。

必要工程の判断の比較（`scripts/review_eval_materials/session-behavior/`）は、同じ条件の試行を[trial.py](../../scripts/review_eval_materials/session-behavior/harness/trial.py)で再実行できる。
手順と採点は[rubric.md](../../scripts/review_eval_materials/session-behavior/rubric.md)「再実行」にあり、実行には認証済みのCodex CLIが要る。
2026年12月1日、Codex CLI 0.172.0で`batch --out <一時領域> 2ee51f912 8e851f1a7 before-search-writing-check`を実行し、比較元と比較先の各1試行が終了コード0で約40秒で終わり、`show`で両試行の操作の順を表示できた。

### 規範の再構成後の確認：2026年11月29日

上表の13スキルについて、変更前の入口と再構成後の入口を照合した。
後から追加された`handle-rule-failure`は比較の母集団に含めない。
起動名を変えず、条件を変更・移設した資料は次のように使い分ける。

| スキル | 判断と資料 |
| --- | --- |
| `adversarial-review` | 重要な変更や設計上の異論で通常レビューと分け、`agent-basics:writing-standards`から品質基準を取得する。 |
| `bugfix` | 期待と観測を分け、問いに応じて原因・類似範囲・防止策の資料を選ぶ。 |
| `check-execution` | 変更前に基点を記録する。`agent-basics:check-execution/references/diagnostics.md`と、検証範囲・受入・性能の資料は工程に応じて取得する。 |
| `explain` | 仕組みの説明と障害診断を分ける。診断は`bugfix`へ渡す。 |
| `fetch-sources` | Web、X、添付資料に応じて取得経路を選び、委譲の取得失敗も扱う。 |
| `formal-verification` | 害と検証によるリスク低減の効果を比べる。作ると決めた後に`agent-basics:formal-verification/references/build-check.md`、運用・統合は`agent-basics:formal-verification/references/maintain-check.md`を読む。 |
| `harden-from-history` | 反復する失敗と対策の費用を比べ、個別の診断と原因是正は`bugfix`へ渡す。 |
| `review-standards` | 初回の観点は`agent-basics:review-standards/references/reviewer.md`、実行レビューは`agent-basics:review-standards/references/execution-review.md`、採否は`agent-basics:reviewee-standards/references/reviewee.md`を読む。 |
| `search` | 先に母集団と手段を定め、不在・件数の判定では結果の完全性を確かめる。 |
| `secret-files` | 作業ツリー外の秘匿値は値を出さず、読取と検索で操作を分ける。 |
| `verify-skill` | 既存の検証手順を先に探し、生成・保守と実際の起動経路による観測を分ける。 |
| `writing-standards` | コードの初回編集は`agent-basics:coding-standards/references/implementation-time.md`、文章は`agent-basics:writing-standards/references/writing.md`、個別言語と契約は作業条件から選ぶ。 |
| `atk-mode` | 作業名は手順書への索引から選ぶ。実行レビューの役割は`agent-toolkit:exec-review-reviewer/SKILL.md`を起動時に受け取る。 |

Claude Codeの同じCLI、Claude Opus 5.5、Readのみの別セッションで各場面の前後を1回ずつ比較した。
初回編集では、変更後の索引を使った最初の試行が内部名だけの改名で契約設計の資料を取得したため、既存の索引に対象外の条件を明記し、同じ入力で確かめ直した。
比較元は上表と同じ比較元を使った。

| 場面 | 原本の取得と適用 | Read回数（前 → 後） | Read応答のバイト数（前 → 後） |
| --- | --- | ---: | ---: |
| 初回編集 | 比較元の試行では変更前の状態を記録すると答えたが、検証時に比較する基点commitを特定しない。比較先の試行では専用の基準を取得し、編集前に基点commitを記録すると判断した。改名だけの説明を省き、コードから読めない並行処理の制約は必要なら残す。契約設計の資料は取得しなかった。 | 7 → 8 | 119,927 → 86,421 |
| 実行レビュー | 両試行とも3経路を分け、代表1件とファイル名だけでは合格にしない。配送済み手順と画面資料は取り直さない。 | 10 → 6 | 133,106 → 60,167 |
| 指摘の採否 | 両試行とも`agent-basics:reviewee-standards/references/reviewee.md`（2026年11月29日の実験当時は分割前の`review-standards`配下にあった）を使い、毎日使う入力の期待値を外さず、公開契約を直して回帰を確かめる。独立レビュー用の資料は取得しなかった。 | 8 → 8 | 63,334 → 100,079 |
| WI起草 | 両試行とも原要求を2件と扱い、既存WIの本文の被覆を見て新規起草か追加を決める。外部資料は取得しなかった。 | 2 → 4 | 44,871 → 48,730 |

初回編集で基点を記録する専用資料の未取得は、比較した前後各1回で1件から0件になった。
初回編集の索引を改稿する前の試行では取得10回で126936バイトだった。
読み取りエラーが多発した初回の試行は同条件比較に含めていない。
模擬起動入力は通常場面で4126バイトから4120バイトになった。
役割配送込みのレビュー場面は42298バイトから45700バイトになった。
配送契約は`startup_documents_test.py::test_role_launch_delivers_contract_and_declared_document`で確かめた。
偽のCodexへ渡す起動要求に宣言した手順の全文が含まれ、追加取得用の資料は含まれなかった。
模擬起動量とRead応答量は実ホストの配送トークン数ではない。
