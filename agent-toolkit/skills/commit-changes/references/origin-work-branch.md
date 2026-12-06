# originの作業ブランチ

担当がpushした作業ブランチを、同名の他者のブランチを上書き・削除せずに作り、役目の後に確実に消すための手順である。

名前に自分のsession IDを含める（レーンは登録のbranch名）。
push前に引き継ぎ記録へ`originの作業branch予定: <branch>`を書き、`git push --porcelain --force-with-lease=refs/heads/<branch>: origin <OID>:refs/heads/<branch>`で同名が無い時だけ作る。
新規作成を確かめてから`originの作業branch作成済み: <branch> <OID>`を書く。
送り直しは記録のOIDをleaseに使い、成功後に記録を直す。
作成済みの記録があり、originの先端が記録のOIDと同じで、開いたPRのheadや他の担当の基点でないものだけを`--force-with-lease=refs/heads/<branch>:<OID>`で消す。
予定だけ・push失敗・所有か用途の不明なrefは保持して報告する。
