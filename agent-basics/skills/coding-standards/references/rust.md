# Rustの仕様と例

OSの乱数源のAPIはrand 0.10以降が[`rand::rngs::SysRng`](https://docs.rs/rand/0.10.4/rand/rngs/struct.SysRng.html)、0.9が`rand::rngs::OsRng`。
`inline const`はRust 1.79以降。
