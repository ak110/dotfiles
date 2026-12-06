# WebAuthnの属性と仕様

資格情報は登録時のRP IDに結び付く。
親ドメインを選ぶと配下のサブドメインからも資格情報を要求できる。
ユーザー検証（UV）を必須にすれば、認証器の所持に加えて、その認証器でのユーザー検証も要求できる。
`preferred` はUVなしでも成功しうる。
条件付きの自動作成はUP・UVが付かない場合がある。

[RP IDの定義](https://www.w3.org/TR/webauthn-3/#relying-party-identifier)
