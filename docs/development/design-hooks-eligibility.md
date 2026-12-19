# 遮断・警告フックの存廃判定の設計記録

[設計記録の索引](design.md)

## 遮断・警告フックの存廃判定と一覧

hookによるチェックを置くかは、QCDでhookの費用と防ぐ手戻りの便益を比べて決める（2026年10月2日、ユーザーの発話）。
誤検出、発火ごとのトークンと実行時間、保守費用が便益に見合わないチェックは置かず、明らかなエージェントの行動誤りを入力から機械的に判定でき費用が小さいチェックは、元へ戻せる誤りを防ぐものでも置く。
不可逆な操作の防止、データ破損の防止、常駐運用の終了保証は、1回の発火でも結果が残るため置く理由になる。
規範の配送と権限の自動許可も、発火・重複・受信量・再取得と保守の費用を比較する。
現行の規定は`agent-basics/skills/agent-hook-design/SKILL.md`「遮断・警告フックの成立条件」にある。

操作の後に対象の公開仕様が定める手段で元の状態へ戻せないことを不可逆と呼ぶ。
操作の種類の名前や過去の分類表の語に頼らず、その手段の有無を公開仕様で確かめて判定する。

下表は現在の判断を示す。
過去の「明らかな行動誤り・低費用」だけをblockの根拠へ流用しない。

| 生成元 | 分類と出力 | 残す目的と境界 |
| --- | --- | --- |
| `pretooluse/agent_checks.py` TaskStop・継続対象 | 実害保護、block | 起動と所有を確かめられない対象の停止・追送を防ぐ。対象IDと記録を照合する |
| `pretooluse/shell_checks.py` heredoc置換・pattern kill | block・warn | heredocの検査でバッククォート置換を直接検出した時と、所有を確かめられない一括終了は拒否する。`$(...)` としてだけ検出した置換はheredocの検査では警告し、他の保護は別に評価する |
| 同 Git commitの書式 | warn | ローカルコミットを止めず、本文の書式とWIファイル名を警告する |
| 同 終端後option・atk出力接続・読み取り述語stderr・rev-parse | 回復可能な支援、warn | 失敗や結果誤認の原因と正しい入力を一度示す。実害保護へ一般化しない |
| 同 WindowsのPATH | 回復可能な支援、warn | Windows上のClaude CodeのBashに限り、ドライブ文字の分断を案内する |
| 同 コンテナーのroot bind mount（`shell_checks_container.py`） | 回復可能な支援、warn | rootで動くコンテナーがホストのディレクトリへ書き込み、ユーザーが消せないroot所有のファイルを残すのを起動前に知らせる |
| `pretooluse/user_facing_checks.py` | 記述言語・支援、warn | AskUserQuestion・ExitPlanModeの本文の言語・文字化け・見送りの句を送る前に知らせ、ユーザーが読めない本文が届くのを防ぐ |
| `pretooluse/task_document_launch.py` | 起動支援、warn | 必須入力の不足、宣言外の説明、自由本文の起動形式を知らせる |
| `pretooluse/content_checks.py` | 回復可能な支援、warn | 文字化け、ツール境界タグ、PowerShellの改行、lockfile・manifestを対象とし、再編集・再生成を案内する |
| `pretooluse/dispatch.py` 背景出力 | 関連操作の支援 | 途中出力の取り扱いを案内する |
| `work_contract.py` 委譲先の全体作業契約 | 関連操作の支援、warn | 原本の変更を「[作業契約の読込](read-triggers-contract.md)」の対象と照合し、各主体に案内する |
| `posttooluse.py` | 観測・配送・出力の変換 | 所有と成果作業の対象を記録し、計画構造、回答UWI、Codexが省略した出力の回収（`codex_truncation.py`）の案内を共通noticeへ集約する。退避出力の置換は結果取得先を保つ。`send_to_user`で送達した報告への警告は、MCPが呼び出しごとに預けた分を同じ呼び出しの添付として届ける（`_common/sent_warnings.py`） |
| `bugfix_gate.py` | 実失敗の観測支援、warn | 検証・CIの実失敗を主体ごとに一度案内する。起動・分類・報告書式を送達とStopの資格にしない |
| `pretooluse/operation_skills.py` 原因分析の記述 | 起動支援、warn | `## 原因分析`だけの行を書く操作で、主体と文脈ごとに`agent-basics:bugfix`の起動を観測していなければ1回案内する（`bugfix-root-cause`）。2026年11月27日（`fd87ad420`）に撤去したが、撤去後にbugfixを起動しないまま原因分析を書く誤りが再発したため2026年12月6日に戻した（AWI 20261205-231226-001） |
| `pretooluse/operation_skills.py` `draft-wi`を経ないAWIの保存 | 起動支援、warn | `agent-toolkit:draft-wi`の起動を観測していない主体がAWIを保存する`atk wi add`（UWI・`--dry-run`・ヘルプを除く）で、主体と文脈ごとに1回、起草者と検収者の決め方と保存後の検収への戻し方を案内する（`draft-wi-unread-add`）。原因分析の記述と同じ起動の観測を使う。保存は止めない |
| `skill_launch_advisor.py` | 起動支援、warn | Claude Codeの最上位のメインで、直近の発話への送達済み応答（Stopでは最後の回答も含む）のいずれにも有効な`分類:`の行が無いとき、書式を発話ごとに1回案内する（`correction-classification-missing`）。`分類:`に是正を含む応答の後に`agent-basics:bugfix`を起動しないまま次のツールを呼ぶかターンを終える時（`bugfix-correction`、Claude Codeのメインだけ）。是正の案内は同じ操作で`correction_record.py`か原因分析の記述の案内が出たときは重ねない。最上位のメインが、ユーザーによる作業`add-awi-by-user`の明示起動後に`agent-toolkit:intake-request`を起動せず`atk wi add`（`--dry-run`を含む）を呼ぶときは、作業の起動ごとに1回案内する（`intake-request-launch`）。Claude Codeの`WebFetch`（REPLの中を含む）がX投稿のURLを取得するとき、同じ呼出主体が`agent-basics:fetch-sources`を起動していなければ投稿ごとに1回案内する（`fetch-sources-x-post`）。いずれも遮断しない |
| `user_prompt_submit.py` | 状態観測・関連規範の配送 | 実ユーザー入力と機械生成を区別する。意味の判定は受領側が文書に従って行う |
| `queued_utterances.py` | 状態観測・関連規範の配送 | Claude Codeでターンの途中に届いた人の発話（`queued_command`）へ、UserPromptSubmitの通常の発話と同じ注記と発話の冒頭を含む「発話の理解」の通知を、次のPostToolUseで発話ごとに1回届ける |
| `rules_context.py`・`rules_context_codex.py` | 起動時の案内の配送 | メインへ入口の起動、委譲先へ入口文書の所在を案内し、一時領域・原記録の所在を届ける。規範の本文は載せない。開始・圧縮という受領境界に対応する |
| `response_language_advisor.py` | 記述言語、warn | メインの最終応答の判定結果を知らせ、再出力は求めない |
| `agents_server_session_advisor.py` | 観測支援、notify | 呼出主体の未観測対象のうち、正常な待機を除いて通知する。応答待ちは同じ返却に1回だけ通知する |
| `user_response_advisor.py` | 可視本文の欠落支援、notify | 人間入力ごとに本文の有無を調べる。回答の内容は判定せず、同じ不足の反復を共通noticeで抑止する |
| `completion_report_gate.py` | 送達前の警告とStopのblock | [終了工程の証拠](design-hooks-termination-evidence.md)から確かめた残件を先に処置し、未送達の報告だけを届ける。通常応答の[判断依頼](design-hooks-stop-handler.md)は終了時に一度見直す |
| `queued_notification_advisor.py` | warn | 未配送対象の受領を一度案内し、通常の終了は止めない |
| 旧`pending_question_advisor.py` | 意味判断、文書へ移管して撤去 | 疑問符・定型表現から質問の意味を推測する終了判定を撤去した。確認の要否は`agent-toolkit:confirm-with-user/SKILL.md`、手段は`agent-toolkit:confirm-with-user/references/presentation.md`が定める |
| `subagent_stop_advisor.py` | warn | 空の返却を知らせる。内部返却の言語は判定しない |
| `repository_protection.py` | 実害保護、block | 別の環境へ渡すべき変更をその場で直接編集・commitする事故を防ぐ。`atk config repos`の明示登録の編集可否だけで判定し、解除の手段を同じ通知で示す |
| `completion_exit_gate.py`・`run_skill_report_gate.py`・`delivered_repost_gate.py` | 終了工程、Stopの判定 | 完了報告の後の自動終了、`atk run-skill`の報告保存、途中の本文の送り方を確かめ、ユーザーが終了を尋ね直す手戻りを防ぐ。判断の経緯は[Stopの判定](design-hooks-stop-handler.md)と[終了工程の証拠](design-hooks-termination-evidence.md)にある |
| `norm_excuse_gate.py` | warn | 既存の規範を理由に再発防止を見送る報告を知らせ、起きた誤りへの対処が見送られるのを防ぐ（[確認と承認](concepts-confirmation-decisions.md#確認と承認)の決定）。言い回しは遮断しない |
| `correction_prevention_advisor.py` | warn | 是正を受けてから`recurrence-review`が終わるまでの間（間の承認ターンをまたぐ場合を含む）、最終応答と`send_to_user`の送達本文に種類の語と要旨で始まる`再発防止:`の行がなければ知らせる。検収が未起動のときはファイル変更・WI保存などを行ったターンや完了報告で、先に`recurrence-review`を起動し合格後に行を書くよう案内する（案を示して返事を待つ段階では出さない）。検収を起動済みで未回収の担当やバックグラウンド処理を待って終えるターンでは出さず、結果を受け取った後に行が欠落していれば行の記載を案内する。`被覆`・`引き継ぎ`の要旨にはWI名・commitのOID・原稿キーの参照のどれかの所在を求め（AWIの保存時の検査と同じ判定）、所在の実在と他の中身は判定せず、記録を読めない時とClaude Codeのメイン以外では判定しない |
| `improvement_status_advisor.py` | warn | 原因を調べないままの`不要`と区分のない後回しを送達・終了の前に知らせ、報告すべき改善点が登録されずに失われるのを防ぐ |
| `permission_denial_notice.py` | 回復可能な支援、warn | 権限拒否の後に質問・報告・終了へ進む前に既存の確認手順を一度示し、拒否の迂回や確認漏れを防ぐ。新しい許可や再試行はしない |
| `clock_claims.py` | 事実の支援、warn | 報告や引数に書いた現在時刻を同じ主体の時刻観測と比べ、推測した時刻を事実として残すのを防ぐ |
| `review_receipt.py` | 受領の支援、warn | レビュー結果の受領で案内した規範を読んだ証拠を、指摘の採否や報告の前に確かめる |
| `completion_guidance.py` | 関連操作の支援 | `implement`で保留を解いた直後と、`add-awi-by-user`・`process-user-comments`でWIを保存・更新した直後に完了報告の残りの工程を案内し、未保存の原稿、未処理の是正、書式と自動終了の抜けを防ぐ |
| `uwi_completion.py`（`posttooluse.py`から呼ぶ） | 観測・配送 | この会話が投入したUWIへのユーザーの回答を知らせ、回答を待つ工程が見落とさずに再開できるようにする |
| `process_wi_notifications.py` | 観測・配送 | 巡回の開始時集合と取り込んだWIを比べ、未通知の新着と回答をオーケストレーターへ届けて見落としを防ぐ |
| `precompact.py` | 費用の支援 | 原本記録から復元できる会話では、圧縮の要約を復元の案内中心に短くするよう求める |
| `git_commit_msg.py` | warn | Gitで直接作ったcommitの本文もツール経由と同じ規則で検査し、書式とWIとの対応の誤りを公開前に直せるようにする。既存のGit hookを先に実行する |
| `permissionrequest.py` | 権限応答 | Claude Codeの設定済みの自動許可を返す。新たな遮断・反復通知を持たない |
| `session_end_cleanup.py`・`session_activity.py`・`stopfailure_notifier.py` | 記録と回収 | 状態の寿命、活動、API失敗を記録する。StopFailureは出力で遮断・通知できず、利用上限の再開予約だけを既存modへ渡す |
| TS `register.ts`・`send_to_user.tsx` | 公開範囲・入力・言語の保護 | 自moduleのメイン専用toolと文字列入力を守り、言語checker障害は許可して一度通知する |
| TS `response_language.ts` | 言語例外、deny・支援通知 | 言語違反を差し戻し、checker利用不能は継続する。同じ障害の再送を抑止する |
| TS `compact_conversation.ts` | 圧縮実行・関連支援 | 自moduleのtool、現在のusageと待機状態を扱う。同じ未完了対象への案内を抑止する |
| TS `session_exit.ts` | 終了要求の実行 | `atk agents-exit-session`の要求があればターン完了で`/exit`を実行する。協調の終了はStopの許可、端末だけの画面、背景待機の不在を確かめ、満たさなければ取り消す |
| TS `usage_limit_resume.ts` | 利用上限の解除後の再開 | 所有する予約を世代で置換し、新turnが始まれば再開を重ねない。上限が継続する間はタイマーだけを更新する |

共通noticeは原因・対象・次の操作を同じ主体と操作範囲に結び付ける。
内容の変化、条件の解消後の再発、別主体を区別し、回数だけの通知とblock昇格を生成しない。
空になった通知はイベントの集約側で配送から除く。
TSの反復抑止は既存modの寿命に合わせたMapを使う。
新しい監視とLLM判定は追加しない。

UserPromptSubmitの180秒ごとの固定手順の再配送は撤去した。
新しい発話の意味を判断する必要性と、同じ一般手順の再注入が必要なことは別であり、定期再注入の追加便益を示す観測を欠いたためである。
一般手順は`agent-toolkit:interpret-user-input/SKILL.md`の既存規範へ保持する。

### 事前に防ぐ型と遮断後に対処する型

blockとwarnは、実行主体が操作の前に条件を満たす事前に防ぐ型と、hookが判定を担い通知が解消手段を示す遮断後に対処する型に分け、費用の小さい型を選ぶ。
規定の本文は`agent-basics/skills/agent-hook-design/references/claude-hooks-block-warn.md`にある。
事前に防ぐ型の費用は、対象の操作のたびに規範が求める事前工程の呼び出しの合計である。
遮断後に対処する型の費用は、実際の遮断回数に、遮断された呼び出しと通知に従った取得の分を掛けた量である。
CodexのBash全文取得は、閾値が出力上限から導かれていなかった間、SKILL.mdなどを読む前に`wc -l`・`wc -c`で行数と容量を測る事前工程を操作のたびに生んでいた。
事前計測の呼び出しは失敗しないため振り返りの候補にも現れず、費用が観測されなかった。
閾値を出力上限から導いた48KiBへ上げると、agent-toolkitの規範Markdownはすべて閾値以下に収まり、遮断は実際に上限を超え得るファイルだけで発火する。
このため同hookを遮断後に対処する型とし、規範から事前計測を撤去した（2026年9月29日、ユーザーが「hook遮断型に統一」を選んだ。48KiBの閾値はエージェントが導いた）。
受信予算を確定できず、十分な予算や正しい分割取得にも警告するため、容量の推測警告と同警告に依存する規範容量テストは2026年11月15日に撤去した。
help・version・未知のオプションから全文取得を推測せず、sed・awkの分類とパイプ・リダイレクトの境界は既存の解析へ保つ。

却下した代替案は次の2つである。

- 事前計測の規範を残して閾値だけ上げる案: 閾値以下のファイルでも読む前の計測の呼び出しが残り、事前工程の費用が減らない
- hookがCodexの設定を読み、閾値を動的に決める案: 設定の所在と優先順位の解決をhookへ持ち込み、出力上限の変更は配布設定の改訂と同じ機会の閾値の見直しで扱えるため、恒常的な複雑性に見合わない

取り消しの難しい操作やデータ破損を防ぐhook（`pkill`・`killall`の遮断など）は、1回の発火でも結果が残るため事前に防ぐ型で扱う。

### 全件確認の経緯（2026年9月26日）

2026年9月26日の見直しは、当時ユーザーが示した基準「通した場合に元へ戻せない結果を防ぐものだけを残す」で行った。
規範の想起、CLI形式の事前検出または文体の検出を目的とするチェックは、可逆な失敗を防ぐに留まるとしてhookから外した。
hookの静的な解析はシェル構文、作業ディレクトリの遷移、ホストの通知挙動を完全には再現できず、判定条件を広く取ったチェックは正当な操作を遮断・警告し、個別の是正を積み重ねる構造になる。
この観測は現行の基準でも増やしすぎを防ぐ費用として扱う。
2026年10月2日に基準をQCDの費用比較へ改めた際、旧基準を根拠に撤去・不採用とした判断と、表に行のなかった存続中のチェックを再評価し、区分に「2026年10月2日再評価」と付けた5行として表へ加えた。
秘匿ファイルの読み取りと編集はauto mode classifierと権限設定が担う（2026年9月26日、ユーザーの発話）。

個人用hookに残るのは、PowerShellの必須ディレクティブ欠落と配布物へのdotfiles固有名混入の警告である。
撤去した配送・検査hook群（180秒ごとの再配送、間隔による日本語指示の再注入、PreToolUseの静的検査約60件など）の初期導入元は一括して確定できない。
残す安全保護の種類とホスト別の撤去は、ユーザーの選択回答に基づく。
旧静的検査には障害報告13件と帰属不明1件の整理があり、品質目的の個々の検査の存廃をこの件数だけで決めない。
2026年11月の効率化の仕組みの棚卸しでもこの撤去を維持し、機能ごとの安全保護は効率化の名目で無効にしない。

2026年10月1日、3日、5日および6日の各節が維持するとした「規範の想起を目的とするチェックをhookに置かない」方針は、この旧基準（元へ戻せない結果を防ぐものだけを残す）から導かれた。
旧基準は2026年10月2日のユーザーの発話で現行の費用比較へ改められた。
以後の採否は`agent-basics:agent-hook-design/SKILL.md`「遮断・警告フックの成立条件」で判定する。
