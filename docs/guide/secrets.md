# 伏せる値と公開前の語

## APIキーなどを伏せる

エージェントが読んだ出力の値が`[伏せた秘匿値: 名前]`に替わる。
ファイルとコマンドが使う値は元のまま残る。
対象はClaude CodeとCodexである。

自動で伏せるものは次のとおりである。

- 名前に`KEY`・`TOKEN`・`SECRET`・`PASSWORD`を含む環境変数の値
- `atk config`に保存した資格情報と、ホームの認証ファイル（Claude・Codex・Antigravity・GitHub CLI・GitLab CLI・npm・PyPI・Docker・Git・SSHの秘密鍵・`~/.env`）
- OpenAI・Anthropic・GitHub・GitLab・Googleのキーの形の文字列と秘密鍵
- Slack・Discord・Power AutomateのWebhook URL

英字だけの語、数値、パスは登録が要る。
8文字未満の値は伏せる対象から外れるため、長い値に替える。

次のものは、元の値のままセッションに入る。

- 自分で入力した文と`@`で参照したファイル
- バックグラウンドの監視の通知
- 分割やbase64で形を変えた値
- Codexの一部のツール（失敗したMCPの結果、実行中の途中の出力）
- AntigravityとOpenCodeのセッション

## 伏せる値を足す

「設定」の「秘匿値」で登録する。

| キー | 書き方 | 保存先 |
| --- | --- | --- |
| `protected_env_names` | 1行1つの環境変数名。`MYCORP_.*`のような正規表現も使える | 同じprivate-notesの全端末 |
| `protected_values` | 1行1つの`名前=値`。`社内キー=/corp_[A-Za-z0-9]{32}/`のように`/`で囲むと正規表現になる | この端末（1分以内に実行中のセッションにも反映される） |

## セッションを共有する前に

端末に残るセッションの記録と、長い出力を退避したファイルには元の値が残る。
共有する前とキーが漏れた範囲を調べる時は、これらのファイルも確かめる。

## 公開前に非公開の語を調べる

「設定」の「秘匿値」で`private_terms`を開き、語をJSONの配列で保存する（`["架空の語","Qz"]`など）。
シェルの履歴に残さないよう画面で入力する。
設定は全端末で共有する。

dotfilesのプッシュと、エージェントの`gh`の投稿（Issue・PR・Release・gist・ラベル・リポジトリの説明）の前に、大文字と小文字を区別せず部分一致で調べ、見つかると止める。
示された箇所を直してやり直す。
非公開のリポジトリへの送信は対象外である。

公開済みの投稿は、process-loopがdotfiles・pyfltr・pytilpack・GLATasks・lc・gv・.githubのIssue・PR・Releaseと、そのコメント・レビューを定期的に調べ、見つけた場所をUWIで知らせる。
直すのは自分で行う。
ブラウザーや`curl`からの投稿は、公開された後のこの点検で見つかる。
gist・ラベル・リポジトリの説明と、画像・添付の中は、この点検の対象外である。
ブラウザーなどで公開する前に自分で確かめる。

ほかのリポジトリのプッシュも調べるには、`atk config repos set <リポジトリ> --path <パス>`で登録して`update-dotfiles`を実行する。
prekがある開発端末では、pyfltr・pytilpack・GLATasks・lc・gv・.githubにpre-pushフックが入る。
既にpre-pushフックがある作業ツリーでは、案内が出た時に次のコマンドをそのフックに足す。
元のフックも標準入力を読む時は、入力を先に保存し、両方へ同じ内容を渡す（渡らないと、語を調べずに送る）。

```sh
uv run --frozen --project "$HOME/dotfiles" python "$HOME/dotfiles/scripts/check_push_terms.py" "$2" || exit 1
```

## 困った時

### 値が伏せられない

`protected_env_names`の欄の下の一覧で状態を見る。

- 「短いため伏せられない」: 8文字以上に替える
- 「普通の語やパスのため伏せていない」: 変数名をそのまま1行で登録する
- 「この端末では未設定」: 名前の誤りか、別の端末の変数である
- 「読めない設定」: 示されたファイルの書式か権限を直す

### Claude Codeで1つも伏せられない

[Mods](claude-code-guide.md#mods)の手順でagent-toolkitのModが読み込まれているか確かめる。

### エージェントのファイルの書き込みが止まる

伏せた印を書くと本物の値が失われるため止めている。
値を自分で書くか、環境変数を参照する書き方に替えさせる。
