# 監査記録: 言語とテスト

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-basics/skills/coding-standards/references/alpinejs.md：CSP対応とセキュリティ：2026年12月12日

- 観測日: 2026年12月12日。
  公式のCSPビルドの資料は、非対応の例に`x-html`と、`x-init`のインライン式から呼ぶ`$el.insertAdjacentHTML()`を挙げる。
  `x-html`の実装と資料をcommit `5e024b4aa33a39cbbc3cafbf5d52cf2e3be2d040`で照合し、リリースタグの版と一致した。
- 観測したバージョン: `@alpinejs/csp` 3.17.6。
- 再検証手段: [3.17.6のCSP資料「HTML Injection」](https://github.com/alpinejs/alpine/blob/5e024b4aa33a39cbbc3cafbf5d52cf2e3be2d040/packages/docs/src/en/advanced/csp.md#html-injection)で、非対応の2つの例と呼び出し位置を確かめる。
  [同版のCSPビルドの`x-html`実装](https://github.com/alpinejs/alpine/blob/5e024b4aa33a39cbbc3cafbf5d52cf2e3be2d040/packages/csp/src/directives/x-html.js)で、`html`ディレクティブが挿入せずエラーを通知することを確かめる。
  別の版を調べるときは、対象版で同じ資料と実装を確認する。

## agent-basics/skills/coding-standards/references/drizzle.md：クエリ・トランザクション・SQLインジェクション対策：2026年9月16日

2026年9月16日、参考実利用バージョンの取得元を確認した。
`~/glatasks/package.json`は`drizzle-orm`を`^0.45.2`、`drizzle-kit`を`^0.31.10`で指定する。
再検証は同ファイルから、この2つの依存のバージョン指定を取得する。
いずれかの依存が更新されたときに再検証する。

## agent-basics/skills/coding-standards/references/gitlab-ci.md：lint / 検証：2026年12月12日

- 観測日: 2026年12月12日。
  公式APIの資料では、CI lintの入口は`POST /projects/:id/ci/lint`（送ったYAMLを検査）と`GET /projects/:id/ci/lint`（リポジトリの構成を検査）だけである。
  GETは`content_ref`を省くと既定ブランチを検査し、どちらも静的チェックと生成のシミュレーション（`dry_run`）を区別する。
  版別資料はSelf-Managed 17.11と既定版で照合した。
  2版の実装では、GET・POSTのどちらも生成シミュレーションに`:push`を渡す。
  実サーバーでのlintとパイプラインの実行は行っていない。
- 観測したバージョン: GitLab 17.11の版別資料、2026年12月12日時点の既定版の資料。
  実装はタグ `v17.11.0`と、観測日当時のcommit `d7b9a6176ab4e279465ba3ee09922cde2b74de47`。
- 再検証手段: [17.11のCI Lint API](https://archives.docs.gitlab.com/17.11/api/lint/)と[既定版のCI Lint API](https://docs.gitlab.com/api/lint/)で、GET・POSTの引数と既定値を比べる。
  イベントはAPI資料ではなく、次の実装で確かめる。
  - `v17.11.0`では、[`lib/api/lint.rb`](https://github.com/gitlabhq/gitlabhq/blob/v17.11.0/lib/api/lint.rb#L31-L70)のGET・POSTから[`lib/gitlab/ci/lint.rb`](https://github.com/gitlabhq/gitlabhq/blob/v17.11.0/lib/gitlab/ci/lint.rb#L37-L53)の`validate`をたどる。
  - 当時のcommitでは、[`lib/api/lint.rb`](https://github.com/gitlabhq/gitlabhq/blob/d7b9a6176ab4e279465ba3ee09922cde2b74de47/lib/api/lint.rb#L45-L89)のGET・POSTから[`lib/gitlab/ci/lint.rb`](https://github.com/gitlabhq/gitlabhq/blob/d7b9a6176ab4e279465ba3ee09922cde2b74de47/lib/gitlab/ci/lint.rb#L57-L141)の`legacy_validate`をたどる。
  - 両版とも`dry_run`が真なら`simulate_pipeline_creation`に入り、GETの`dry_run_ref`・POSTの`ref`で対象を選んでも、`Ci::CreatePipelineService#execute`に渡すイベントは`:push`であることを確かめる。
  - 現行環境を再検証するときは、対象ホストの`/api/v4/version`で`version`と`revision`を確認し、その版のAPI資料と対応する実装をたどる。
    当時のcommitの結果とは区別して記録する。

## agent-basics/skills/writing-standards/references/textlint-violations.md：逐語引用の検出範囲：2026年9月5日

本表は2026年9月5日に実際に動かして確かめた結果である。
次の1文を地の文、引用ブロック、フェンス付きコードブロックへ置いた3つのサンプルファイルを作成し、pyfltr 3.17.8の`textlint`・`colloquial-check`にかけた。

```text
警告を出すと思う。
```

地の文では口語表現チェックとtextlintの弱い表現がいずれも検出され、引用ブロックではtextlintの弱い表現だけが検出され、フェンス付きコードブロックではいずれも検出されなかった。
em-dash（U+2014）を含む同じ形のサンプルを`scripts/check_dash.py`にかけたところ、引用ブロックでは検出され、フェンス付きコードブロックでは検出されなかった。
再検証は同じ3つのサンプルファイルを再度作成し、同じ手順で検出の有無を対にして確認する。

## agent-basics/skills/coding-standards/references/python.md：実行環境：2026年8月17日

2026年8月17日、Linux・uv 0.12.3で、依存メタデータが同一でパスだけが異なるPEP 723スクリプトを`uv run --script`で実行すると、スクリプトごとにvenvを再構築することを確認した。
パッケージと解決結果のキャッシュは共有され、ウォーム状態での再構築は1秒未満だった。
再検証は同じ`# /// script`ブロックを持つスクリプトを2つのパスへ置き、`uv --version`を記録したうえで順に実行し、uvのキャッシュディレクトリ配下の環境の数と所要時間を比べる。

## agent-basics/skills/coding-standards/references/python.md：静的解析の誤検出と抑制：2026年10月20日

- 観測日: 既存調査記録を2026年10月20日に確認した。
  元の観測日は未確認。
  同記録はLinuxで`sys.platform`による`msvcrt`と`fcntl`の分岐importを抑止なしで解析し、`msvcrt`だけに診断1件が出たと報告している。
  今回の文書追随では同じ解析を再実行していない
- 観測したバージョン: pylint 4.1.3、astroid 4.3.4
- 再検証手段: 同じ分岐importを一時Pythonファイルへ保存し、`uv run --frozen pylint --disable=all --enable=import-error <絶対パス>`で解析する。
  Windowsでは`fcntl`側の診断を対照取得する。
  pylintの`checkers/imports.py`にある`_ignore_import_failure`がOS分岐を除外しないことも確認する

## agent-basics/skills/coding-standards/references/python.md：テストコード（pytest）：2026年10月20日

- 観測日: 既存調査記録を2026年10月20日に確認した。
  元の観測日は未確認。
  同記録はpyfltrのWindows CI実行39222530624で`Popen.pid`と子の自己申告PIDの不一致を観測したと報告している。
  修正commit `60161d7`後の実行39227766095は成功とされる。
  今回の文書追随ではWindows上で再現していない
- 観測したバージョン: uvが作成したWindows runnerの仮想環境。
  観測したPythonの正確なバージョンは未確認。
  Python公式`Doc/library/venv.rst`の3.7.2の変更記録はredirectorの仕様の根拠であり、観測したバージョンとは区別する
- 再検証手段: Windows仮想環境の`sys.executable`で子を起動し、`Popen.pid`と子の`os.getpid()`の標準出力を比べる。
  子の自己申告PIDとの一致を求める試験と、`Popen.pid`をプロセスの木の根として停止・生存確認に使うテストを分けて確認する

## agent-basics/skills/coding-standards/references/sqlalchemy.md：問い合わせと属性代入の順序：2026年9月14日

2026年9月14日、SQLAlchemy 2.0.52の公式文書で、`autoflush`を無効にしていない`Session`がORM対応の問い合わせ前に保留変更をflushすることと、`Session.flush()`で明示的にflushできることを確認した。
2026年9月13日のAWIは、SQLAlchemy 2.0.51を使うアプリケーションで、保留中のUPDATEが一意制約へ違反するケースと、保留中のINSERTが`NOT NULL`制約へ違反するケースを確認した記録を持つ。
同記録ではautoflushの無効化が同じ処理単位で追加した設定を読むテストを失敗させ、入力検証前の無条件な問い合わせが`Session`未開始のテストを失敗させた。
再検証ではSQLAlchemy 2.0系の公式文書にある`Session Basics`の`Flushing`節と`Session.flush()`のAPI説明を確認する。
あわせて、保留中のUPDATEとINSERTの後にORMへ問い合わせるテストで、問い合わせ前に各制約違反が送出されることを確認する。
問い合わせを属性代入前かつ入力検証後へ移し、保留変更の反映が必要な箇所だけ明示的にflushした状態で、入力エラーと同じ処理単位の読み取りを対にして確認する。

## agent-basics/skills/coding-standards/references/svelte.md：Runes・attachment・スニペット：2026年12月12日

- 観測日: 2026年12月12日。
  公式資料はattachmentを「available in Svelte 5.29 and newer」とし、attachmentはeffectの中で動き、同期的に読んだリアクティブな値だけを追跡して再実行する。
  5.29.0の実装を照合し、資料と一致した。
- 観測したバージョン: Svelte 5.29.0。
- 再検証手段: [`{@attach}`の公式資料](https://svelte.dev/docs/svelte/@attach)の冒頭で、利用可能な版と実行・再実行・後片付けの条件を確かめる。
  [`$effect`の依存の説明](https://svelte.dev/docs/svelte/$effect#Understanding-dependencies)で、同期的に読む値と`await`の後などで読む値の扱いを比べる。
  [Svelte 5.29.0の`attachments.js`](https://github.com/sveltejs/svelte/blob/svelte%405.29.0/packages/svelte/src/internal/client/dom/elements/attachments.js)の`attach`で、関数の取得と実行が`effect`の内側にあることを確かめる。

## agent-basics/skills/agent-document-standards/references/role-standards.md：Claude Codeのfrontmatter：2026年8月19日

2026年8月19日、`skills`で宣言したスキルの本文がサブエージェントへ注入される際に、所在ディレクトリの絶対パスの表示が付随することをサブエージェントの記録で確認した。
公式ドキュメントはこの表示を記載していない。
再検証は`skills`を宣言した定義から起動したサブエージェントの記録を読み、注入されたスキル本文の直前または直後に所在の絶対パスが現れるかを確認する。

## agent-basics/skills/agent-document-standards/references/role-standards.md：コンテキスト境界：2026年9月13日

2026年9月13日時点で、`main`と名前付きエージェントを列挙した名簿はClaude Code v2.1.206以降で付くことを確認した。
再検証は`tools`に`SendMessage`を含む定義を、ほかの名前付きエージェントが稼働するセッションから起動し、サブエージェントの記録に名簿が現れるかと`claude --version`のバージョンを確認する。

## agent-basics/skills/writing-standards/references/text-checks.md：textlint・typos指摘への修正方針とチェッカー規則：2026年9月10日

2026年9月10日、pyfltr 3.17.9のtextlintと本リポジトリの`.textlintrc.yaml`（`preset-jtf-style`の`1.1.3.箇条書き`を`shouldUsePoint: false`で運用する設定）で確認した。
すべての項目が句点で終わる順序付きリストは同ルールへ一致0件であった。
同じリストの1項目へ空行で区切った入れ子の箇条書きと段落を追加すると、句点で終わる他の4項目へ箇条書きの文末から句点を外す指摘が返った。
入れ子を独立した節へ移して各項目を1行に戻すと、再び一致0件であった。
再検証は同じ順序付きリストについて入れ子を含む写しと含まない写しを作成し、`--commands=textlint`を指定した同じコマンドで一致件数を比べる。

## agent-basics/skills/agent-hook-design/references/hook-implementation.md：子Claudeへ環境値を渡す：2026年10月22日

Claude Codeの[公式環境変数資料](https://code.claude.com/docs/en/env-vars)と[settings資料](https://code.claude.com/docs/en/settings)を参照する。
settingsのenvは変数を削除できず、空の値はBash・MCPサーバー・hookへ継承される。
SDK 0.2.168の起動環境はos.environへoptions.envを重ねるため、agents_serverの起動時に隔離対象を取り除く。
2026年10月21日の観測では、設定に接続変数がない環境でも、委譲先のBashへ26変数が空の値で渡った。
再検証はAPI環境ファイルを設定し、user・project・local設定のenvへ同じキーを持つ場合と持たない場合で、新規・再開した子の変数名と空値の件数だけを比較する。
SDK・process-loop・可用性確認の起動環境と合成settingsを合わせた結果は、claude_connection_test.pyとruntime_isolation_test.pyの回帰検証で確認する。
本記録の過去の実機観測はリポジトリ外の作業記録に記された結果であり、今回の原稿作成担当による認証を伴う実機再測定は未実施である。

## agent-basics/skills/formal-verification/references/build-check.md：操作列と独立モデルの例：2026年12月6日

- 観測日: 2026年12月6日。
  例の元は`agent-toolkit/agent_toolkit/_atk/git_sync_property_test.py`の`test_generated_operations_preserve_history_and_uncommitted_content`である。
  Linux（負荷平均約11）で`--hypothesis-seed=0`を指定して実行した。
  変更なしの実行は成功し、試験本体の所要は1.70〜2.04秒、pytest全体は4.07〜9.63秒だった。
  負の対照Aは、`agent-toolkit/agent_toolkit/_atk/git_sync.py`の`_pull_impl`の末尾の`try`にある`_rebase_onto_upstream(private_notes, run_git=run_git)`（基点の276行）を置き換えた。
  置換後は`run_git(["reset", "--keep", "@{u}"], private_notes)`で、同じファイルの`_recover_push_divergence`側の同名の呼び出しは変えない。
  `assert observed == local_changes`が`local-0.txt`の欠落で失敗し、縮小を含む所要は164.66秒だった（CPUの上限超過も報告）。
  負の対照Bは、`_pull_impl`の`if is_worktree_dirty(private_notes, result_runner=result_runner):`（基点の270行、2つの回復関数の後で分岐とdirtyが重なるときだけ通る分岐）の内側の先頭へ1行を足した。
  足した行は`run_git(["checkout", "--", "."], private_notes)`で、直後の`_forward_error_output(merge_error)`以降は変えない。
  dirty判定より前に置くと別の経路と失敗になるため、この位置に限る。
  `base.txt`の内容の比較が`'base\n' == 'uncommitted\n'`で失敗し、所要は84.10秒だった。
  どちらも縮小後の反例は`choices=[0, 0, 0, 0, 0, 0, 0, 0]`で、固定の前置きの列だけで失敗した。
  対照の後に`git checkout -- agent-toolkit/agent_toolkit/_atk/git_sync.py`で戻し、差分がないことを確かめてから同じコマンドで成功した（1 passed）。
- 観測したバージョン: Hypothesis 6.170.24、pytest 9.2.0、Git 2.34.1、基点commit `25566573beef57c1924f59c27830ac4a021fd8e3`。
- 再検証手段: 既存の差分を壊さないよう、`.claude/skills/develop-dotfiles/references/worktree.md`「作業ツリーの準備」の手順で回収予定の作業ツリーを作り、`make sync`で環境をそろえる。
  その作業ツリーで、変更なし、負の対照A、負の対照Bの各状態について次のコマンドを実行する。
  `UV_NO_SYNC=true uv run --frozen pytest -p no:cacheprovider -q "<上記ファイル>::<上記試験>" --hypothesis-seed=0 --durations=1`
  Aは`local-0.txt`の欠落、Bは`base.txt`の内容の差で失敗することを確かめる。
  各対照の後は`git checkout -- agent-toolkit/agent_toolkit/_atk/git_sync.py`で戻し、`git diff --quiet`の成功と試験の成功を確かめる。
  最後に`atk trial-worktree finish <id> --expected-path <作成先> --discard`で作業ツリーを回収する。
