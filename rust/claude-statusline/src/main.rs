//! 単一バイナリに2モードを持たせる理由は、GitHub Releaseの配布アセットを1個に抑え、post_apply側のダウンロード・配置ロジ
//! ックを単純化するため。 pyfltr: allow-comment(判断の理由)

mod agents_server;
mod agy;
mod render;
mod statusline;

use std::io::Read as _;

fn main() {
    let mode = std::env::args().nth(1);
    let run = match mode.as_deref() {
        Some("statusline") => statusline::run,
        Some("agy-statusline") => agy::run,
        _ => {
            eprintln!("usage: claude-statusline <statusline|agy-statusline>");
            std::process::exit(1);
        }
    };
    let mut raw = String::new();
    if std::io::stdin().read_to_string(&mut raw).is_ok() {
        run(&raw);
    }
}
